import 'dart:convert';

import 'package:aa_preview_table/aa_preview_table.dart';

import 'file_store.dart';

/// Shared load/save for an associative array persisted as a single JSON file —
/// the one implementation behind every AA-at-rest catalog (models, inventory,
/// …), so path resolution, empty/absent handling, and pretty-printing live in
/// exactly one place.
///
/// On disk the file is the canonical **AssociativeArrayTable** shape
/// (`AAschema/schemas/rcvs.json`) — parallel `{ "rows", "cols", "vals" }`. This
/// is the single AA JSON contract shared by D4M.dart, D4M.py, and the
/// DoubleTouch backend, so every party round-trips the identical JSON.
///
/// Files resolve under the repo `storage/` tree by default, overridable per run
/// with `--dart-define=DN_STORAGE_DIR=/path` (run.sh DV passes it). Reads and
/// writes go through a [FileStore]: the disk on macOS, the backend's `/store`
/// endpoint in a browser.
class AaFile {
  /// Filename within the storage directory (e.g. `models_aa.json`).
  final String fileName;

  /// Full path override, for tests or a deliberate location. When null the file
  /// resolves to `<storageDir>/<fileName>`. Disk only: on web the backend decides
  /// where the file lives, so this is ignored.
  final String? overridePath;

  late final FileStore _store;

  /// The file's path *within* [_store].
  late final String _path;

  /// [store] replaces the platform default (tests).
  AaFile(this.fileName, {this.overridePath, FileStore? store}) {
    final override = overridePath;
    if (store != null) {
      _store = store;
      _path = fileName;
    } else if (override != null) {
      final slash = override.lastIndexOf('/');
      _store = createFileStore(root: slash < 0 ? '.' : override.substring(0, slash));
      _path = override.substring(slash + 1);
    } else {
      _store = createFileStore();
      _path = fileName;
    }
  }

  /// Read the file as an associative array. Absent, empty, or non-AA files yield
  /// an empty [AaPayload] rather than throwing.
  Future<AaPayload> load() async => decode(await loadRaw());

  /// Decode a parallel AA envelope; anything else → empty AA.
  ///
  /// Accepts both plural keys (`rows`/`cols`/`vals`) and singular variants
  /// (`row`/`col`/`val`) produced by D4M.py's `to_json()`.
  static AaPayload decode(Object? json) {
    if (json is! Map<String, dynamic>) return const AaPayload();
    // Normalise singular → plural so fromJson always sees consistent keys.
    final m = <String, dynamic>{
      'rows': json['rows'] ?? json['row'],
      'cols': json['cols'] ?? json['col'],
      'vals': json['vals'] ?? json['val'],
    };
    if (m['cols'] is! List) return const AaPayload();
    return AaPayload.fromJson(m);
  }

  /// Read and JSON-decode the raw file contents, or null when absent/empty. For
  /// callers that must also tolerate a non-AA legacy shape (e.g. inventory's old
  /// plain-array file) before deciding how to parse.
  Future<Object?> loadRaw() async {
    final text = await _store.read(_path);
    if (text == null) return null;
    final raw = text.trim();
    if (raw.isEmpty) return null;
    return jsonDecode(raw);
  }

  /// Persist [aa] in canonical `{rows, cols, vals}` form, pretty printed,
  /// creating the directory if needed.
  Future<void> save(AaPayload aa) => _store.write(
    _path,
    const JsonEncoder.withIndent('  ').convert(aa.toJson()),
  );

  /// Group an AA's triples by row into `{row: {col: val}}`. The returned map is
  /// a `LinkedHashMap`, so iterating it yields rows in first-appearance order.
  static Map<String, Map<String, String>> groupByRow(AaPayload aa) {
    final byRow = <String, Map<String, String>>{};
    final n = aa.cols.length < aa.rows.length ? aa.cols.length : aa.rows.length;
    for (var i = 0; i < n; i++) {
      (byRow[aa.rows[i]] ??= <String, String>{})[aa.cols[i]] = aa.vals[i]
          .toString();
    }
    return byRow;
  }
}
