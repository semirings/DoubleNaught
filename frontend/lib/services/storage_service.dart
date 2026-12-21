import 'dart:convert';

import 'file_store.dart';

/// JSON-record persistence for the DoubleNaught front-end.
///
/// Each record is a JSON file under the repo's `storage/` folder (the same
/// visible location [InventoryStore] uses), so saved state sits next to
/// `inventory.json` where the developer can find it — *not* in the macOS
/// app-support container.
///
/// Reads and writes go through a [FileStore]: the disk on macOS, the backend's
/// `/store` endpoint in a browser. The method signatures are the same either way.
class StorageService {
  /// Explicit directory, for tests or a deliberate override. When null the
  /// service uses [defaultStorageDir] (`--dart-define=DN_STORAGE_DIR=/path`
  /// overrides it per run; run.sh DV passes it). Disk only: on web the backend
  /// decides where the files live.
  final String? overridePath;

  final FileStore _store;

  /// [store] replaces the platform default (tests).
  StorageService({this.overridePath, FileStore? store})
    : _store = store ?? createFileStore(root: overridePath);

  /// Absolute path of the storage directory (for status messages).
  String get storageDirPath => overridePath ?? defaultStorageDir;

  String _pathFor(String key) => '$key.json';

  /// Read and decode the JSON record stored under [key], or `null` if absent.
  Future<Map<String, dynamic>?> read(String key) async {
    final contents = await _store.read(_pathFor(key));
    if (contents == null || contents.trim().isEmpty) return null;
    return jsonDecode(contents) as Map<String, dynamic>;
  }

  /// Encode and write [value] as the JSON record under [key].
  Future<void> write(String key, Map<String, dynamic> value) => _store.write(
    _pathFor(key),
    const JsonEncoder.withIndent('  ').convert(value),
  );

  /// Delete the record stored under [key]; returns true if a file was removed.
  Future<bool> delete(String key) => _store.delete(_pathFor(key));

  /// List the keys of all stored records (filenames without the `.json` suffix).
  Future<List<String>> keys() async {
    final names = await _store.list('');
    return [
      for (final n in names)
        if (n.endsWith('.json')) n.substring(0, n.length - '.json'.length),
    ];
  }
}
