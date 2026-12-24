# USDBindings

This repository builds the WebAssembly USD bindings
(`usdWebViewBindings.js`, `usdWebViewBindingsModule.js`,
`usdWebViewBindingsModule.wasm`) used by the MaterialX Playground USD Scene
viewer (https://github.com/joaovbs96/MaterialXPlayground), from OpenUSD and
the USD Working Group's `usd-wg-webview`, plus a set of local patches.

## Upstream sources

| submodule | commit |
|---|---|
| OpenUSD | `ee47c679abde5b467a7b6a41f3b2285564a4222e` (`v26.08`; built with Imaging and MaterialX on, GL off, OpenSubdiv static) |
| MaterialX | `7b64921ef1d42f2d57871e9d2c43dc11f041f26b` |
| usd-wg-webview | `ff6e3890a8e6cd92bfbdea61560da6e2ec8d6d6e` |

## Patches

All patches live in `patches/` as `.cpp.in`/`.cmake.in` templates. `build.py`
applies each one to the submodule working trees at build time, so the
submodules must not be committed with patches inside them.

| template | upstream file | fixes |
|---|---|---|
| `emit-material-interface-values.cpp.in` | `materials.cpp` (`_AppendMtlxInputXml`) | a shader input connected to a Material/NodeGraph interface input lost that connection instead of resolving through it |
| `preserve-material-texcoord.cpp.in` | `materials.cpp` (`_AppendMtlxInputXml`) | any input literally named `texcoord` was dropped even when authored or connected |
| `evaluate-material-values-at-stage-start.cpp.in` | `materials.cpp` (`_AppendMtlxInputXml`) | values were read at USD default time, missing time-sampled attributes; reads now use the stage's start time code |
| `emit-scene-transforms.cpp.in` | `stageApi.cpp` (`ExtractTransformsAtTime`) | only mesh transforms were emitted; camera and light transforms are now included |
| `emit-material-displacement-terminal.cpp.in` | `materials.cpp` | only a hard-coded `surfaceshader` terminal was emitted and the shader lookup picked by traversal order rather than the authored connection; displacement is now typed and resolved correctly |
| `material-mtlx-reference-lookup.cpp.in` | `materials.cpp` (`_GetMaterialXReferenceForMaterialPrim`) | a material composed from a `.mtlx` file under a Scope that references several `.mtlx` files resolved to the Scope's first reference; it now resolves to the arc whose layer defines the material prim (nearest prim first), falling back to the old first-reference walk |
| `configure-bindings-link.cmake.in` | `CMakeLists.txt` | pins OpenSubdiv to its static archive, exposes the bindings link optimization level as a cache variable, and raises the wasm32 memory ceiling to 4 GiB (`-sMAXIMUM_MEMORY=4294967296`, `USD_WEBVIEW_MAXIMUM_MEMORY`) |
| `stage-export.cpp.in` | new `src/stageExport.cpp`, plus `CMakeLists.txt` and `bindings.cpp` | adds `ExportStage`, which writes a USD stage (usda/usdc/usdz) from Playground meshes, cameras, lights, generic extra prims (`extraPrims`, e.g. a DomeLight) and MaterialX materials, either referencing the `.mtlx` files or flattened into native UsdShade networks |
| WASM platform guard | `pxr/imaging/hgi/hgi.cpp` | adds a WASM branch to the platform Hgi dispatch, without which the file does not compile under Emscripten |
| path pool regions | `pxr/usd/sdf/path.h`, `pathNode.cpp` | reserves the `SdfPath` node pools in small regions on WASM, where a reservation is real memory, so the default regions grow the heap far beyond what a stage needs |
| geomprop streaming (`expand-float-primvar.cpp.in` + `emit-geomprops.cpp.in`) | `unifiedDriver.cpp` | lets `geompropvalue` MaterialX nodes read any scalar or vector primvar, not only `st` and `normals` |

## Build

Prerequisites: emsdk 6.0.13, CMake 3.31.4, Python 3.11, and on Windows Visual
Studio with Ninja on PATH. An OpenUSD SDK root is passed with `--root`.

```
python build.py --root <sdk root>
```

If `wasm-opt` fails during the optimized bindings link, re-link just the
bindings phase at `-O0`:

```
python build.py --root <sdk root> --force bindings --bindings-link-o0
```

Compilation stays Release either way; only the bindings link optimization
level changes. CI links optimized.

Output lands in `<root>/out/usdWebViewBindingsModule.{js,wasm}`. Logs land in
`<root>/logs/{materialx,usd,bindings}.log`.

A build must pass these static checks on the produced module: no dynamic
linking imports (no `dylink` section, no `dynamicLibraries` entry, no
GOT-relocation imports), an import table limited to the `env` and
`wasi_snapshot_preview1` modules, and a growable wasm32 linear memory capped
at 4 GiB (see Memory).

Releases are built by CI (`.github/workflows/build.yml`) from a pushed tag
`v<major>.<minor>.<patch>`, after the fixtures below and the static checks
above both pass. The GitHub Release for that tag carries
`usdWebViewBindings.js`, `usdWebViewBindingsModule.js`,
`usdWebViewBindingsModule.wasm`, a `SHA256SUMS` file with their hashes, and a
`LICENSES.txt` with the notices of everything linked into the module, written
by `scripts/collect_licenses.py`. MaterialX Playground's `scripts/vendor.mjs`
pins a specific release by its asset URL and the matching `SHA256SUMS` hash,
the same way it pins every other third-party download.

## Tests

Eight fixtures live in `tests/`, one `.mjs` runner each, most paired with one `.usda` stage. `tests/check-wasm-imports.test.mjs` unit-tests the static checks. Run one against a build's output directory:

```
node tests/material-interface-inline.mjs <out dir>
```

An `-O0` bindings link turns on Emscripten `ASSERTIONS`, and its web/worker glue then refuses to start under Node, so local fixture runs need an optimized link (CI links `-O2`).

- `material-interface-inline` covers shader inputs connected to a
  Material/NodeGraph interface input.
- `material-texcoord-inline` covers connected, literal, and implicit
  `texcoord` inputs.
- `material-time-samples-inline` covers values resolved at the stage's
  start time code instead of USD default time.
- `time-sampled-scene-transforms` covers time-sampled Mesh, Camera, and
  DomeLight transforms.
- `material-displacement-terminal-inline` covers the displacement terminal
  following the authored connection instead of traversal order.
- `material-mtlx-scope-references` covers a Scope that references two `.mtlx` files (one material each): every material resolves to the file that defines it, and a material with its own targeted reference keeps it.
- `path-pool-memory` covers the heap size after a small stage, and a stage with enough paths to need several pool regions.
- `export-stage-extra-prims` covers `ExportStage` `extraPrims`: a DomeLight with `inputs:texture:file`, `inputs:texture:format`, `inputs:intensity`, a color, a custom attribute and a rotation matrix round-trips through usda (reference mode), usdc and usdz (networks mode); the usdz reopens with no texture beside it; unknown prim types, unknown `sdfType`s, schema type mismatches, relative, hyphenated or spaced paths, invalid attribute names, short matrices, relationship names, out of range integers and missing assets only warn; it also checks `GetBindingsCapabilities()`.

## Capabilities

`Module.GetBindingsCapabilities()` returns `{ exportStage: 1, extraPrims: 1, materialXScopeLookup: 1, maxMemoryBytes: <number> }` so JS can feature-detect this build's patches without probing. A module without the function predates them (`typeof Module.GetBindingsCapabilities !== 'function'`). `maxMemoryBytes` is Emscripten's runtime heap ceiling (4294901760 for the 4 GiB build). Flags are only ever added, each as the number 1.

## Memory

The bindings are wasm32 with `ALLOW_MEMORY_GROWTH` and `MAXIMUM_MEMORY=4294967296` (4 GiB, the whole 32-bit address space; Emscripten's default and the earlier releases stop at 2 GiB). The wasm memory maximum is 65536 pages; the JS glue reports a heap maximum one page short (4294901760), which is Emscripten's own guard. `scripts/check-wasm-imports.mjs` fails a build whose memory is not growable to exactly 65536 pages or is memory64.

wasm64 (Memory64) is deliberately not adopted yet. Upstream usd-wg-webview ships a second wasm64 runtime (8 GiB) beside wasm32 since PR #33, but it needs a separate SDK build with `-sMEMORY64=1`, costs explicit bounds checks on every memory access, adds a second ~20 MB module per package, and Safari plus older VS Code builds still need wasm32. `build.py` refuses to patch a bindings `CMakeLists.txt` that mentions `MEMORY64`.

## ExportStage

`Module.ExportStage(spec)` writes a stage from JS data and returns `{ ok, error?, warnings: string[], files: [{ path, bytes }] }`. Besides `workDir`, `rootLayer`, `materialMode`, `package`, `upAxis`, `metersPerUnit`, `defaultPrim`, `materials`, `meshes`, `cameras` and `lights`, the spec takes an optional `extraPrims` array for any concrete USD prim type the dedicated lists do not cover (dome and area lights first):

```js
extraPrims: [{
  path: '/Root/Environment/Dome',      // absolute prim path; missing parents become Xforms
  typeName: 'DomeLight',               // any concrete schema type: RectLight, DiskLight, CylinderLight, ...
  matrix: [/* 16 numbers */],          // optional; three.js column-major order, as lights and cameras (alias: transform)
  attributes: [                        // optional
    { name: 'inputs:texture:file', sdfType: 'asset', value: 'textures/sky.exr' },
    { name: 'inputs:texture:format', sdfType: 'token', value: 'latlong' },
    { name: 'inputs:intensity', sdfType: 'float', value: 1.5 },
    { name: 'inputs:color', sdfType: 'color3f', value: [1, 1, 1] },
  ],
  assets: ['textures/sky.exr'],        // optional; checked to exist and to be an asset attribute value
}]
```

- `sdfType` is any Sdf value type name (`float`, `double`, `int`, `bool`, `token`, `string`, `asset`, `color3f`, `float3`, `vector3f`, `quatf`, `matrix4d`, ...); array and half types are not supported. Scalars take a number (or a boolean for `bool`), tuples an array of numbers, quaternions `[real, i, j, k]`.
- An attribute the schema already declares keeps the schema's type; a different C++ type is a warning. Other names are authored as custom attributes.
- `asset` values are paths relative to `workDir` (or absolute paths inside it). They are authored layer-relative (`./...`), so they are written, flattened and packaged exactly like texture paths: kept relative in usda/usdc, and copied into the usdz.
- Prim paths (here and in `meshes`, `materials`, `cameras`, `lights`) and attribute names are checked as plain ASCII identifiers (`[A-Za-z_][A-Za-z0-9_]*` per `/` or `:` part) before USD parses them, because the Sdf path parser reports bad input by throwing and a throw aborts the module. A name such as `env-map` is therefore rejected, not escaped.
- Bad input never aborts the export: an invalid path or attribute name, an existing prim, a matrix that is not 16 finite numbers, an unknown or non-concrete `typeName`, an unknown `sdfType`, a schema relationship name, a value that does not fit (including out of range integers and asset paths with control characters), a missing asset, or a listed asset that is no attribute's value each add a warning and skip that prim or attribute.

## Using the artifact in MaterialX Playground

MaterialX Playground's `scripts/vendor.mjs` pins the upstream
`usd-wg-webview` artifact by URL and sha256. A locally built artifact is
installed over `vendor/usd-webview-bindings/` with that repository's install
script, and `npm run vendor` restores the pinned fetch.

## Licence

This repository's own files are licensed under the Apache License 2.0 (see
`LICENSE` and `NOTICE`). OpenUSD keeps its `LICENSE.txt` (Apache 2.0 with
Pixar's modified trademark section), MaterialX is Apache 2.0, and
usd-wg-webview is BSD 3-Clause. Patched upstream files and the templates
that modify them stay under the upstream licence. The built artifact also
links oneTBB (Apache 2.0), OpenSubdiv (Apache 2.0 with Pixar's modified
trademark section) and the Emscripten runtime libraries. A distribution of it
carries all of these licence texts.
