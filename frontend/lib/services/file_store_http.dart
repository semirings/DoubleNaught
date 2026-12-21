import 'dart:convert';

import 'package:http/http.dart' as http;

import '../backend_config.dart';
import 'file_store_base.dart';

/// [FileStore] that reads and writes through the backend's `/store` endpoint
/// (`backend/src/double_touch/store_router.py`). This is what the web build uses,
/// since a browser cannot open the storage files itself.
class HttpFileStore implements FileStore {
  /// [baseUrl] defaults to [BackendConfig.baseUrl]. [client] is injected in
  /// tests; when null each call uses (and closes) its own client.
  HttpFileStore({String? baseUrl, http.Client? client})
    : _baseUrl = baseUrl ?? BackendConfig.baseUrl,
      _client = client;

  final String _baseUrl;
  final http.Client? _client;

  /// `<base>/store/<path>`, each segment encoded on its own so the slashes that
  /// separate directories stay slashes.
  Uri _fileUri(String path) {
    final encoded = path.split('/').map(Uri.encodeComponent).join('/');
    return Uri.parse('$_baseUrl/store/$encoded');
  }

  Future<http.Response> _send(
    Future<http.Response> Function(http.Client c) call,
    String what,
  ) async {
    final own = _client == null ? http.Client() : null;
    try {
      return await call(_client ?? own!);
    } catch (e) {
      // Type name only: the raw exception can carry the host and port.
      throw StoreException('Backend unreachable while $what (${e.runtimeType})');
    } finally {
      own?.close();
    }
  }

  static String _detailOf(http.Response r) {
    try {
      final body = jsonDecode(utf8.decode(r.bodyBytes));
      if (body is Map && body['detail'] != null) return '${body['detail']}';
    } catch (_) {
      // Not JSON; fall through to the status line.
    }
    return 'HTTP ${r.statusCode}';
  }

  @override
  Future<String?> read(String path) async {
    final r = await _send((c) => c.get(_fileUri(path)), 'reading $path');
    if (r.statusCode == 404) return null;
    if (r.statusCode != 200) {
      throw StoreException(
        'Could not read $path: ${_detailOf(r)}',
        statusCode: r.statusCode,
      );
    }
    // Decode the bytes ourselves; `r.body` guesses a charset from the headers.
    return utf8.decode(r.bodyBytes);
  }

  @override
  Future<void> write(String path, String content) async {
    final r = await _send(
      (c) => c.put(
        _fileUri(path),
        headers: const {'Content-Type': 'text/plain; charset=utf-8'},
        body: utf8.encode(content),
      ),
      'writing $path',
    );
    if (r.statusCode != 200) {
      throw StoreException(
        'Could not write $path: ${_detailOf(r)}',
        statusCode: r.statusCode,
      );
    }
  }

  @override
  Future<bool> delete(String path) async {
    final r = await _send((c) => c.delete(_fileUri(path)), 'deleting $path');
    if (r.statusCode == 404) return false;
    if (r.statusCode != 200) {
      throw StoreException(
        'Could not delete $path: ${_detailOf(r)}',
        statusCode: r.statusCode,
      );
    }
    return true;
  }

  @override
  Future<bool> exists(String path) async {
    final slash = path.lastIndexOf('/');
    final dir = slash < 0 ? '' : path.substring(0, slash);
    final name = slash < 0 ? path : path.substring(slash + 1);
    return (await list(dir)).contains(name);
  }

  @override
  Future<List<String>> list(String dir) async {
    final uri = Uri.parse(
      '$_baseUrl/store',
    ).replace(queryParameters: {if (dir.isNotEmpty) 'prefix': dir});
    final r = await _send((c) => c.get(uri), 'listing $dir');
    if (r.statusCode != 200) {
      throw StoreException(
        'Could not list $dir: ${_detailOf(r)}',
        statusCode: r.statusCode,
      );
    }
    final body = jsonDecode(utf8.decode(r.bodyBytes));
    final files = body is Map ? body['files'] : null;
    if (files is! List) {
      throw StoreException('Could not list $dir: unexpected response');
    }
    return [for (final f in files) '$f'];
  }
}
