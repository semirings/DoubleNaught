import 'file_store_base.dart';

/// The web side of the conditional import in `file_store.dart`: there is no disk
/// to open in a browser. [createFileStore] never calls this on web (it picks the
/// HTTP store), so reaching it means a store was wired up wrongly.
FileStore createDiskFileStore(String root) => throw UnsupportedError(
  'Direct file storage is not available in the browser; '
  'the web build stores through the backend (HttpFileStore).',
);
