import 'dart:convert';

import 'package:http/http.dart' as http;

import '../backend_config.dart';

/// One model in the Load Model cache, as `/models/*` reports it.
class ModelCacheEntry {
  /// `org/name@rev` for Hugging Face, an absolute path for a file.
  final String key;

  /// `hf` | `file`.
  final String kind;

  /// The repo id (hf) or the path (file).
  final String source;
  final String revision;

  /// The local path. Empty while a download is still needed.
  final String path;
  final String format;
  final int sizeBytes;

  /// `cached` | `downloaded` | `needs_download` | `missing`.
  final String status;

  const ModelCacheEntry({
    required this.key,
    this.kind = '',
    this.source = '',
    this.revision = '',
    this.path = '',
    this.format = '',
    this.sizeBytes = 0,
    this.status = '',
  });

  factory ModelCacheEntry.fromJson(Map<String, dynamic> j) => ModelCacheEntry(
        key: j['key'] as String? ?? '',
        kind: j['kind'] as String? ?? '',
        source: j['source'] as String? ?? '',
        revision: j['revision'] as String? ?? '',
        path: j['path'] as String? ?? '',
        format: j['format'] as String? ?? '',
        sizeBytes: (j['sizeBytes'] as num?)?.toInt() ?? 0,
        status: j['status'] as String? ?? '',
      );

  bool get isHf => kind == 'hf';
  bool get isMissing => status == 'missing';

  /// What goes in the Load Model source field to select this entry.
  String get sourceText {
    if (!isHf) return source.isNotEmpty ? source : key;
    return revision.isEmpty || revision == 'main' ? source : '$source@$revision';
  }
}

/// Client for the Load Model cache routes (`backend/src/double_touch/model_cache.py`).
class ModelCacheApi {
  final String baseUrl;

  /// Injected in tests. When null, each call uses (and closes) its own client.
  final http.Client? client;

  const ModelCacheApi({this.baseUrl = BackendConfig.baseUrl, this.client});

  static const _headers = {'Content-Type': 'application/json'};
  static const _fast = Duration(seconds: 30);

  /// A download is as long as the model is large; do not give up on it early.
  static const _download = Duration(hours: 2);

  Future<Map<String, dynamic>> _call(
    String method,
    String path, {
    Map<String, dynamic>? body,
    required Duration timeout,
  }) async {
    final own = client == null ? http.Client() : null;
    final transport = client ?? own!;
    try {
      final uri = Uri.parse('$baseUrl$path');
      final res = await (method == 'GET'
              ? transport.get(uri)
              : transport.post(uri, headers: _headers, body: jsonEncode(body)))
          .timeout(timeout);
      final decoded = res.body.isEmpty ? null : jsonDecode(res.body);
      if (res.statusCode != 200) {
        throw ModelCacheException(_detail(decoded) ?? res.body, res.statusCode);
      }
      return decoded as Map<String, dynamic>;
    } finally {
      own?.close();
    }
  }

  static String? _detail(Object? decoded) {
    if (decoded is Map && decoded['detail'] != null) {
      final d = decoded['detail'];
      return d is String ? d : jsonEncode(d);
    }
    return null;
  }

  /// Every entry the node has resolved, each re-checked on disk.
  Future<List<ModelCacheEntry>> entries() async {
    final j = await _call('GET', '/models/cache', timeout: _fast);
    return [
      for (final e in (j['entries'] as List? ?? const []))
        ModelCacheEntry.fromJson(e as Map<String, dynamic>),
    ];
  }

  /// Is [source] held? When not, how large is the download? Never downloads.
  Future<ModelCacheEntry> check(String source) async => ModelCacheEntry.fromJson(
        await _call('POST', '/models/check',
            body: {'source': source}, timeout: _fast),
      );

  /// Use the cache. A miss downloads only when [download] is true; otherwise
  /// the answer is `needs_download`.
  Future<ModelCacheEntry> resolve(String source, {bool download = false}) async =>
      ModelCacheEntry.fromJson(
        await _call(
          'POST',
          '/models/resolve',
          body: {'source': source, 'download': download},
          timeout: download ? _download : _fast,
        ),
      );

  /// Drop [source] from the index. Files go only with [deleteFiles], and only
  /// for a Hugging Face entry.
  Future<void> forget(String source, {bool deleteFiles = false}) async {
    await _call('POST', '/models/forget',
        body: {'source': source, 'deleteFiles': deleteFiles}, timeout: _fast);
  }
}

class ModelCacheException implements Exception {
  final String message;
  final int statusCode;

  ModelCacheException(this.message, this.statusCode);

  @override
  String toString() => message;
}
