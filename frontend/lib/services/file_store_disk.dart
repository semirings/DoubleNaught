import 'dart:io';

import 'file_store_base.dart';

/// [FileStore] over a directory on disk. This is how the macOS app has always
/// stored its state; the only change is that it now sits behind [FileStore].
///
/// Imported only where `dart:io` exists (see `file_store.dart`), so it is never
/// compiled into the web build.
class DiskFileStore implements FileStore {
  DiskFileStore(this.root);

  /// The storage directory; every path is relative to it.
  final String root;

  File _file(String path) => File('$root/$path');

  @override
  Future<String?> read(String path) async {
    final f = _file(path);
    if (!await f.exists()) return null;
    return f.readAsString();
  }

  @override
  Future<void> write(String path, String content) async {
    final f = _file(path);
    if (!await f.parent.exists()) await f.parent.create(recursive: true);
    await f.writeAsString(content);
  }

  @override
  Future<bool> delete(String path) async {
    final f = _file(path);
    if (!await f.exists()) return false;
    await f.delete();
    return true;
  }

  @override
  Future<bool> exists(String path) => _file(path).exists();

  @override
  Future<List<String>> list(String dir) async {
    final d = Directory(dir.isEmpty ? root : '$root/$dir');
    if (!await d.exists()) return const [];
    final names = <String>[];
    await for (final e in d.list()) {
      if (e is File && e.path.endsWith('.json')) {
        names.add(e.uri.pathSegments.last);
      }
    }
    return names;
  }
}

/// Factory the platform-neutral code reaches through a conditional import.
FileStore createDiskFileStore(String root) => DiskFileStore(root);
