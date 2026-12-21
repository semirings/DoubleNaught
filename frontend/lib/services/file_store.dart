import 'package:flutter/foundation.dart' show kIsWeb;

import '../config/env.dart';
import 'file_store_base.dart';
import 'file_store_http.dart';
// dart:io exists on macOS/desktop/mobile but not in a browser. The disk store is
// only imported where it does, so it never reaches the web build.
import 'file_store_disk_stub.dart'
    if (dart.library.io) 'file_store_disk.dart'
    as disk;

export 'file_store_base.dart';
export 'file_store_http.dart' show HttpFileStore;

/// The storage directory on the machine running the app. Overridable per run with
/// `--dart-define=DN_STORAGE_DIR=/path` (run.sh passes it); defaults to the repo
/// `storage/` folder so a debug app writes somewhere the developer is watching.
/// Not used on web, where the backend decides where the files live.
String get defaultStorageDir => getEnvVar(
  'DN_STORAGE_DIR',
  defaultValue: '/Users/gcr/populi.Wk/DoubleNaught/storage',
);

/// The [FileStore] for this platform: the backend's `/store` endpoint in a
/// browser, otherwise a directory on disk ([root], or [defaultStorageDir]).
FileStore createFileStore({String? root}) =>
    kIsWeb ? HttpFileStore() : disk.createDiskFileStore(root ?? defaultStorageDir);
