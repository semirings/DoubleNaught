// The storage layer the stores now sit on: DiskFileStore (macOS), HttpFileStore
// (web, via the backend's /store endpoint), and the stores themselves running
// over an in-memory FileStore so their behaviour does not depend on either.

import 'dart:convert';
import 'dart:io';

import 'package:aa_preview_table/aa_preview_table.dart';
import 'package:double_vision/models/workflow.dart';
import 'package:double_vision/services/aa_file.dart';
import 'package:double_vision/services/file_store.dart';
import 'package:double_vision/services/file_store_disk.dart';
import 'package:double_vision/services/storage_service.dart';
import 'package:double_vision/services/workflow_store.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

/// A FileStore held in a map. `list(dir)` mirrors the disk and HTTP stores:
/// `.json` files directly inside [dir], by bare name.
class MemoryFileStore implements FileStore {
  final Map<String, String> files = {};

  @override
  Future<String?> read(String path) async => files[path];

  @override
  Future<void> write(String path, String content) async =>
      files[path] = content;

  @override
  Future<bool> delete(String path) async => files.remove(path) != null;

  @override
  Future<bool> exists(String path) async => files.containsKey(path);

  @override
  Future<List<String>> list(String dir) async {
    final prefix = dir.isEmpty ? '' : '$dir/';
    return [
      for (final p in files.keys)
        if (p.startsWith(prefix) &&
            !p.substring(prefix.length).contains('/') &&
            p.endsWith('.json'))
          p.substring(prefix.length),
    ];
  }
}

void main() {
  group('DiskFileStore', () {
    late Directory tmp;
    late DiskFileStore store;

    setUp(() async {
      tmp = await Directory.systemTemp.createTemp('dn_file_store_');
      store = DiskFileStore(tmp.path);
    });

    tearDown(() async {
      if (await tmp.exists()) await tmp.delete(recursive: true);
    });

    test('write then read round-trips, creating parent directories', () async {
      await store.write('workflows/a.json', '{"x": 1}');
      expect(await store.read('workflows/a.json'), '{"x": 1}');
      expect(File('${tmp.path}/workflows/a.json').existsSync(), isTrue);
    });

    test('an absent file reads as null, an empty one as the empty string', () async {
      expect(await store.read('nope.json'), isNull);
      await store.write('empty.json', '');
      expect(await store.read('empty.json'), '');
    });

    test('delete reports whether a file was removed', () async {
      await store.write('a.json', '{}');
      expect(await store.delete('a.json'), isTrue);
      expect(await store.delete('a.json'), isFalse);
      expect(await store.exists('a.json'), isFalse);
    });

    test('list returns only .json files directly inside the directory', () async {
      await store.write('w/b.json', '{}');
      await store.write('w/a.json', '{}');
      await store.write('w/deeper/c.json', '{}');
      await File('${tmp.path}/w/notes.txt').writeAsString('x');

      expect((await store.list('w'))..sort(), ['a.json', 'b.json']);
      expect(await store.list('missing'), isEmpty);
    });

    test('list of the root names the files at the top level', () async {
      await store.write('inventory.json', '{}');
      expect(await store.list(''), ['inventory.json']);
    });
  });

  group('HttpFileStore', () {
    late List<http.Request> seen;

    HttpFileStore storeWith(http.Response Function(http.Request r) answer) {
      seen = [];
      return HttpFileStore(
        baseUrl: 'http://backend:8400',
        client: MockClient((r) async {
          seen.add(r);
          return answer(r);
        }),
      );
    }

    test('read GETs /store/<path> and returns the body as UTF-8', () async {
      final store = storeWith(
        (r) => http.Response.bytes(utf8.encode('{"c": "café"}'), 200),
      );
      expect(await store.read('workflows/a.json'), '{"c": "café"}');
      expect(seen.single.method, 'GET');
      expect(seen.single.url.toString(), 'http://backend:8400/store/workflows/a.json');
    });

    test('read maps 404 to null', () async {
      final store = storeWith((r) => http.Response('{"detail":"no"}', 404));
      expect(await store.read('a.json'), isNull);
    });

    test('read throws StoreException on other failures, with the backend detail', () async {
      final store = storeWith(
        (r) => http.Response('{"detail":"not a valid store path"}', 400),
      );
      expect(
        () => store.read('a.json'),
        throwsA(
          isA<StoreException>()
              .having((e) => e.statusCode, 'statusCode', 400)
              .having((e) => e.message, 'message', contains('not a valid store path')),
        ),
      );
    });

    test('write PUTs the text as UTF-8 bytes', () async {
      final store = storeWith((r) => http.Response('{"path":"a.json","bytes":3}', 200));
      await store.write('categories/categories.json', '{"é":1}');
      final r = seen.single;
      expect(r.method, 'PUT');
      expect(r.url.path, '/store/categories/categories.json');
      expect(utf8.decode(r.bodyBytes), '{"é":1}');
    });

    test('write throws on a non-200 response', () async {
      final store = storeWith((r) => http.Response('{"detail":"too big"}', 413));
      expect(() => store.write('a.json', 'x'), throwsA(isA<StoreException>()));
    });

    test('delete: 200 is true, 404 is false', () async {
      var status = 200;
      final store = storeWith((r) => http.Response('{}', status));
      expect(await store.delete('a.json'), isTrue);
      expect(seen.single.method, 'DELETE');
      status = 404;
      expect(await store.delete('a.json'), isFalse);
    });

    test('list passes the directory as ?prefix= and returns the names', () async {
      final store = storeWith(
        (r) => http.Response('{"prefix":"workflows","files":["a.json","b.json"]}', 200),
      );
      expect(await store.list('workflows'), ['a.json', 'b.json']);
      expect(seen.single.url.path, '/store');
      expect(seen.single.url.queryParameters, {'prefix': 'workflows'});
    });

    test('list of the root sends no prefix', () async {
      final store = storeWith((r) => http.Response('{"prefix":"","files":[]}', 200));
      await store.list('');
      expect(seen.single.url.queryParameters, isEmpty);
    });

    test('exists is a listing lookup on the parent directory', () async {
      final store = storeWith(
        (r) => http.Response('{"prefix":"workflows","files":["a.json"]}', 200),
      );
      expect(await store.exists('workflows/a.json'), isTrue);
      expect(await store.exists('workflows/zzz.json'), isFalse);
      expect(seen.first.url.queryParameters, {'prefix': 'workflows'});
    });

    test('each path segment is encoded, the separators are not', () async {
      final store = storeWith((r) => http.Response('', 404));
      await store.read('a b/c#d.json');
      expect(seen.single.url.toString(), 'http://backend:8400/store/a%20b/c%23d.json');
    });

    test('an unreachable backend is a StoreException that does not leak the host', () async {
      final store = HttpFileStore(
        baseUrl: 'http://backend:8400',
        client: MockClient((r) async => throw const SocketException('boom backend:8400')),
      );
      expect(
        () => store.read('a.json'),
        throwsA(
          isA<StoreException>().having(
            (e) => e.message,
            'message',
            allOf(contains('unreachable'), isNot(contains('boom'))),
          ),
        ),
      );
    });

    test('a list reply without a files array is an error, not an empty list', () async {
      final store = storeWith((r) => http.Response('{"oops":1}', 200));
      expect(() => store.list('w'), throwsA(isA<StoreException>()));
    });
  });

  group('the stores over a FileStore', () {
    late MemoryFileStore mem;
    setUp(() => mem = MemoryFileStore());

    test('StorageService round-trips, lists keys, and deletes', () async {
      final s = StorageService(store: mem);
      expect(await s.read('review_1'), isNull);
      await s.write('review_1', {'a': 1});
      await s.write('review_2', {'b': 2});

      expect(await s.read('review_1'), {'a': 1});
      expect((await s.keys())..sort(), ['review_1', 'review_2']);
      expect(mem.files.keys, containsAll(['review_1.json', 'review_2.json']));

      expect(await s.delete('review_1'), isTrue);
      expect(await s.delete('review_1'), isFalse);
    });

    test('StorageService treats an empty file as absent', () async {
      mem.files['blank.json'] = '  \n';
      expect(await StorageService(store: mem).read('blank'), isNull);
    });

    test('AaFile saves the canonical triples and loads them back', () async {
      final f = AaFile('categories/categories.json', store: mem);
      expect((await f.load()).rows, isEmpty);

      await f.save(AaPayload(rows: ['r1'], cols: ['c1'], vals: ['v1']));
      expect(mem.files.keys, ['categories/categories.json']);

      final back = await f.load();
      expect(back.rows, ['r1']);
      expect(back.cols, ['c1']);
      expect(back.vals.map((v) => '$v'), ['v1']);
    });

    test('AaFile loadRaw is null for absent and empty files', () async {
      final f = AaFile('x.json', store: mem);
      expect(await f.loadRaw(), isNull);
      mem.files['x.json'] = '\n';
      expect(await f.loadRaw(), isNull);
    });

    test('WorkflowStore writes under workflows/, lists, reads, and deletes', () async {
      final store = WorkflowStore(store: mem);
      const wf = Workflow(
        version: '0.1.0',
        nodes: [
          WorkflowNode(id: 1, type: 'prompt_node', x: 0, y: 0),
          WorkflowNode(id: 2, type: 'segForgeNode', x: 100, y: 0),
        ],
        edges: [
          WorkflowEdge(from: PortRef(nodeId: 1, idx: 0), to: PortRef(nodeId: 2, idx: 1)),
        ],
      );

      expect(await store.exists('demo'), isFalse);
      await store.write('demo', 'Demo', wf);
      expect(mem.files.keys, ['workflows/demo.json']);
      expect(await store.exists('demo'), isTrue);

      final listed = await store.list();
      expect(listed.map((m) => (m.slug, m.name, m.nodeCount, m.edgeCount)), [
        ('demo', 'Demo', 2, 1),
      ]);

      final back = await store.read('demo');
      expect(back, isNotNull);
      expect(back!.nodes.map((n) => n.id), [1, 2]);
      expect(back.edges.single.to.idx, 1);

      expect(await store.delete('demo'), isTrue);
      expect(await store.list(), isEmpty);
    });

    test('WorkflowStore.list skips a corrupt file instead of failing', () async {
      final store = WorkflowStore(store: mem);
      mem.files['workflows/bad.json'] = '{not json';
      await store.write('ok', 'Ok', const Workflow(version: '0.1.0', nodes: [], edges: []));
      expect((await store.list()).map((m) => m.slug), ['ok']);
    });
  });
}
