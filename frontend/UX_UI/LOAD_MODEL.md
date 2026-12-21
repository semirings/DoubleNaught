# Load Model — source, cache, Execute

Status: decided; backend route built (`/models/*`), node not yet changed.

## 1. What the node is

Load Model turns one **source** into a local model other nodes can use. It is a
cache: a source already held is used as is; a source not held is downloaded once,
then held. Nothing downstream downloads anything.

A source is any of: a Hugging Face id (`org/name`), a pinned id (`org/name@rev`,
default `main`), a `huggingface.co` URL (a `/tree/<rev>` is honoured), or an
absolute path on this machine.

## 2. Controls

| Control | Behaviour |
| --- | --- |
| **Source field** | Text. The usual way to set the source. |
| **`url` input port** (optional) | When wired, its value replaces the field. The field then shows that value greyed out, so there is exactly one live source. |
| **Pick list** | The cache entries (`GET /models/cache`). Choosing one fills the source field. Entries whose files have gone show as *missing*. |
| **Wait** | Checked by default. |
| **Execute** | Resolves the source. |
| **Forget** (on a list entry) | Removes the index entry only. Files are removed only after a separate confirmation, and only for Hugging Face entries; a path you supplied is never deleted. |

Why both a field and a port: typing once is the common case, and a port-only node
would need a URL Source node in every workflow. The port exists for sources that
arrive from upstream (URL Source, an S script). Same rule as `urlIn` today.

## 3. Cache

- Key: `org/name@rev`, or the absolute path.
- Hugging Face's own cache (`~/.cache/huggingface/hub`) is the store, so models
  already downloaded are hits. `storage/model_cache.json` is an index of what the
  node has resolved, nothing more.
- A path is **referenced, not copied**. A moved file reports *missing*.
- Gated models: the token is read from `HF_TOKEN` (or `HUGGING_FACE_HUB_TOKEN`) in
  the backend's environment. It is never stored, sent to the frontend or logged.

## 4. When it runs (execution model §8)

| State | Behaviour |
| --- | --- |
| Cache hit | Free. May run when its inputs arrive, even with Wait checked. |
| Cache miss | A download: cost and side effect. Never runs from Go, from an arriving wire or from a `trigger`. Only the node's own Execute downloads. The node shows "needs download, about N GB; press Execute", with the size read from the repository first. |
| Missing path | Error: "no such file or folder". |

Load Model has no required data input, so it is a root and may take the optional
`trigger` port (§8.2). A trigger releases a *hit*; it does not release a download.

## 5. Output

One row, `model:<name>`, as today, now with real values:

`displayName`, `sourceType` (`huggingface` | `file`), `pathOrUrl` (**the local
path**), `format` (`safetensors`, `gguf`, `pytorch`, `directory`, or the file
extension), `sizeBytes`, `revision`, `status` (`cached` | `downloaded`). `task` is
left empty: the repository does not reliably say.

Consumers read `pathOrUrl` and never fetch. The Model Classifier must stop letting
`pipeline(...)` download; it loads from the path.

## 6. Backend routes (built)

| Route | Purpose |
| --- | --- |
| `GET /models/cache` | Entries, each re-checked on disk. |
| `POST /models/check` `{source}` | `cached` / `needs_download` (+ `sizeBytes`) / `missing`. Never downloads. |
| `POST /models/resolve` `{source, download}` | Hit returns the entry. Miss returns `needs_download` unless `download: true`. |
| `POST /models/forget` `{source, deleteFiles}` | Drops the index entry; files only on request. |

Errors: 422 bad source, 404 missing path, 502 repository unreachable, unknown or
gated without a token.

## 7. Still to do

1. Node: add the field, make `url` optional, wire the pick list, call `check` on
   change (debounced) and `resolve` on Execute.
2. Move the catalog's descriptor writes (`models_rcvs.json`) onto the new index, or
   keep both until nothing reads the old file.
3. Model Classifier loads from the path.
4. Download progress (a long download currently blocks the request).
