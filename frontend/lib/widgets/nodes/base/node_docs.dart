import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_markdown_plus/flutter_markdown_plus.dart';

/// Per-node documentation, one Markdown file per node type.
///
/// The file for a node of type `model_classifier` is
/// `docs/nodes/model_classifier.md` (bundled via `pubspec.yaml`). A node with no
/// file simply shows no "?" button — see [NodeDocs.assetFor] and [NodeDocs.exists].
/// The node's source carries only a one-line summary and a pointer here.
class NodeDocs {
  const NodeDocs._();

  /// Asset path for the doc of node [type].
  static String assetFor(String type) => 'docs/nodes/$type.md';

  static Set<String>? _manifest;

  /// Whether [asset] is bundled. False (never throws) if the manifest cannot be read.
  static Future<bool> exists(String asset) async {
    try {
      _manifest ??=
          (await AssetManifest.loadFromAssetBundle(rootBundle)).listAssets().toSet();
      return _manifest!.contains(asset);
    } catch (_) {
      return false;
    }
  }

  /// Opens [asset] in a dialog titled [title].
  static Future<void> show(BuildContext context, String title, String asset) {
    return showDialog<void>(
      context: context,
      builder: (ctx) => Dialog(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 640, maxHeight: 640),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Padding(
                padding: const EdgeInsets.fromLTRB(20, 12, 8, 0),
                child: Row(
                  children: [
                    Expanded(
                      child: Text(title,
                          style: Theme.of(ctx).textTheme.titleMedium),
                    ),
                    IconButton(
                      tooltip: 'Close',
                      icon: const Icon(Icons.close, size: 18),
                      onPressed: () => Navigator.of(ctx).pop(),
                    ),
                  ],
                ),
              ),
              const Divider(height: 1),
              Expanded(
                child: FutureBuilder<String>(
                  future: rootBundle.loadString(asset),
                  builder: (_, snap) {
                    if (snap.hasError) {
                      return const Center(child: Text('Could not load this document.'));
                    }
                    if (!snap.hasData) {
                      return const Center(child: CircularProgressIndicator());
                    }
                    return Markdown(data: snap.data!, selectable: true);
                  },
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

/// The "?" in a node's title bar. Renders nothing until it knows [asset] exists.
class NodeDocButton extends StatelessWidget {
  final String title;
  final String asset;

  const NodeDocButton({super.key, required this.title, required this.asset});

  @override
  Widget build(BuildContext context) {
    return FutureBuilder<bool>(
      future: NodeDocs.exists(asset),
      builder: (context, snap) {
        if (snap.data != true) return const SizedBox.shrink();
        return IconButton(
          tooltip: 'Documentation',
          iconSize: 16,
          padding: EdgeInsets.zero,
          constraints: const BoxConstraints.tightFor(width: 24, height: 24),
          icon: const Icon(Icons.help_outline),
          onPressed: () => NodeDocs.show(context, title, asset),
        );
      },
    );
  }
}
