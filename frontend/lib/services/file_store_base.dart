/// Where DoubleNaught keeps its JSON state, as seen by the Dart stores.
///
/// The stores ([AaFile], [StorageService], [WorkflowStore]) used to open files
/// with `dart:io`, which a browser does not have. They now talk to a
/// [FileStore]: paths are **relative to the storage root** (`inventory.json`,
/// `workflows/alpha.json`), and where the bytes actually go is the store's
/// business.
///
///  * macOS / desktop: `DiskFileStore` reads and writes the files directly.
///  * web: `HttpFileStore` asks the backend's `/store` endpoint to do it.
///
/// Both address the same files, so a workflow saved from the iPad is the same
/// file the Mac app opens.
abstract class FileStore {
  /// The text of the file at [path], or null when there is no such file.
  ///
  /// An empty file is returned as `''`, not null; whether empty means "absent"
  /// is a decision for the caller, as it was before this interface existed.
  Future<String?> read(String path);

  /// Create or overwrite the file at [path], creating parent directories.
  Future<void> write(String path, String content);

  /// Remove the file at [path]; true if a file was removed, false if absent.
  Future<bool> delete(String path);

  /// Whether a file exists at [path].
  Future<bool> exists(String path);

  /// The names of the `.json` files directly inside [dir] ('' is the root),
  /// unsorted, without the directory prefix. An absent directory is empty.
  Future<List<String>> list(String dir);
}

/// A store operation failed (as opposed to "the file is not there", which is a
/// normal null/false result).
class StoreException implements Exception {
  final String message;

  /// HTTP status when the failure came from the backend.
  final int? statusCode;

  const StoreException(this.message, {this.statusCode});

  @override
  String toString() => message;
}
