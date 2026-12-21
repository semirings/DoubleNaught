import 'dart:io';

import 'package:flutter_test/flutter_test.dart';

import 'package:double_vision/config/node_registry.dart';
import 'package:double_vision/widgets/nodes/base/node_docs.dart';

void main() {
  test('Model Classifier has a bundled doc', () {
    final f = File(NodeDocs.assetFor('model_classifier'));
    expect(f.existsSync(), isTrue);
    expect(f.readAsStringSync().trim(), isNotEmpty);
  });

  // Reports (does not fail on) nodes still without a doc, so the backfill is visible.
  test('lists nodes without docs', () {
    final missing = [
      for (final n in nodeTypes)
        if (!File(NodeDocs.assetFor(n.type)).existsSync()) n.type,
    ];
    // ignore: avoid_print
    print('Nodes without docs (${missing.length}): ${missing.join(', ')}');
  });
}
