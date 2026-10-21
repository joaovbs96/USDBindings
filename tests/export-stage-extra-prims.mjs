import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const repo = path.resolve(import.meta.dirname, '..');
const bindingsDir = path.resolve(process.argv[2] || path.join(repo, 'out'));
const jsPath = path.join(bindingsDir, 'usdWebViewBindingsModule.js');
const wasmPath = path.join(bindingsDir, 'usdWebViewBindingsModule.wasm');
assert.ok(fs.existsSync(jsPath), `missing bindings JS: ${jsPath}`);
assert.ok(fs.existsSync(wasmPath), `missing bindings WASM: ${wasmPath}`);

const wasm = new Uint8Array(fs.readFileSync(wasmPath));
const factory = (await import(pathToFileURL(jsPath).href)).default;
const Module = await factory({
  instantiateWasm(imports, receiveInstance) {
    WebAssembly.instantiate(wasm, imports).then(({ instance }) => receiveInstance(instance));
    return {};
  },
});

// A 2x1 Radiance HDR: the bindings only move bytes, so any payload works.
const hdr = new Uint8Array([
  ...new TextEncoder().encode('#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n-Y 1 +X 2\n'),
  128, 64, 32, 129, 32, 64, 128, 129,
]);
// three.js column-major makeRotationY(30 deg), the layout ExportStage reads.
const angle = Math.PI / 6;
const c = Math.cos(angle);
const s = Math.sin(angle);
const matrix = [c, 0, -s, 0, 0, 1, 0, 0, s, 0, c, 0, 0, 0, 0, 1];
const domePath = '/Root/Environment/Dome';

const spec = (rootLayer, materialMode, pkg) => ({
  workDir: '/export-dome',
  rootLayer,
  materialMode,
  package: pkg,
  upAxis: 'Y',
  extraPrims: [
    {
      path: domePath,
      typeName: 'DomeLight',
      matrix,
      attributes: [
        { name: 'inputs:texture:file', sdfType: 'asset', value: 'env.hdr' },
        { name: 'inputs:texture:format', sdfType: 'token', value: 'latlong' },
        { name: 'inputs:intensity', sdfType: 'float', value: 2.5 },
        { name: 'inputs:color', sdfType: 'color3f', value: [1, 0.5, 0.25] },
        { name: 'playground:note', sdfType: 'string', value: 'custom attribute' },
        { name: 'inputs:exposure', sdfType: 'float7', value: 1 },
        { name: 'inputs:normalize', sdfType: 'float', value: 1 },
        { name: 'inputs:bad-name', sdfType: 'float', value: 1 },
        { name: 'inputs:', sdfType: 'float', value: 1 },
        { name: 'light:filters', sdfType: 'float', value: 1 },
        { name: 'playground:count', sdfType: 'int', value: 1e30 },
      ],
      assets: ['env.hdr', 'missing.hdr'],
    },
    { path: '/Root/Nope', typeName: 'NotARealPrimType', attributes: [] },
    { path: 'relative/path', typeName: 'RectLight' },
    // Hyphenated names used to abort the runtime inside the Sdf path parser.
    { path: '/Root/Lights/env-map', typeName: 'DomeLight' },
    { path: '/Root/Lights/Bad Name', typeName: 'RectLight' },
    { path: '/Root/Lights/Short', typeName: 'RectLight', matrix: [1, 0, 0] },
  ],
});

const numbers = (text) => (String(text).match(/-?\d+(\.\d+)?(e-?\d+)?/g) || []).map(Number);
const near = (a, b, msg) => {
  assert.equal(a.length, b.length, msg);
  a.forEach((v, i) => assert.ok(Math.abs(v - b[i]) < 1e-6, `${msg}: ${a} vs ${b}`));
};

const summary = {};
try {
  Module.InitializeRuntime();
  const caps = Module.GetBindingsCapabilities();
  assert.equal(caps.extraPrims, 1);
  assert.equal(caps.materialXScopeLookup, 1);
  assert.equal(caps.exportStage, 1);
  assert.ok(caps.maxMemoryBytes > 2 ** 31, `maxMemoryBytes ${caps.maxMemoryBytes} exceeds 2 GiB`);
  summary.capabilities = { ...caps };
  Module.FS_createPath('/', 'export-dome', true, true);
  Module.FS_createDataFile('/export-dome', 'env.hdr', hdr, true, true, true);

  const cases = [
    ['scene.usda', 'reference', 'none'],
    ['scene.usdc', 'networks', 'none'],
    ['scene.usda', 'networks', 'usdz'],
  ];
  for (const [rootLayer, materialMode, pkg] of cases) {
    const result = Module.ExportStage(spec(rootLayer, materialMode, pkg));
    const warnings = Array.from({ length: result.warnings.length }, (_, i) => result.warnings[i]);
    assert.equal(result.ok, true, `export ${rootLayer}/${pkg} failed: ${result.error} ${warnings}`);
    const has = (needle) => warnings.some((w) => w.includes(needle));
    assert.ok(has("unknown prim type 'NotARealPrimType'"), 'unknown prim type warns');
    assert.ok(has("unknown sdfType 'float7'"), 'unknown sdfType warns');
    assert.ok(has('does not match the schema type'), 'schema type mismatch warns');
    assert.ok(has('must be an absolute prim path'), 'relative path warns');
    assert.ok(has('missing.hdr does not exist'), 'missing listed asset warns');
    assert.ok(!has('env.hdr is not the value'), 'env.hdr is an asset attribute value');
    assert.ok(has("'/Root/Lights/env-map'"), 'hyphenated path warns instead of aborting');
    assert.ok(has("'/Root/Lights/Bad Name'"), 'path with a space warns');
    assert.ok(has('matrix must have 16 finite numbers'), 'short matrix warns');
    assert.ok(has("'inputs:bad-name': invalid name"), 'hyphenated attribute name warns');
    assert.ok(has("'inputs:': invalid name"), 'empty namespace part warns');
    assert.ok(has('declares it as a relationship'), 'relationship name warns');
    assert.ok(has("'playground:count': value does not fit"), 'out of range int warns');

    const file = result.files[0];
    const bytes = new Uint8Array(file.bytes);
    // Reopen in a directory holding only the exported file (plus the texture
    // when it is not packaged), so a usdz must be self-contained.
    const dir = `/reopen-${pkg}-${rootLayer.replace('.', '-')}`;
    Module.FS_createPath('/', dir.slice(1), true, true);
    Module.FS_createDataFile(dir, file.path, bytes, true, true, true);
    if (pkg !== 'usdz') Module.FS_createDataFile(dir, 'env.hdr', hdr, true, true, true);
    const stagePath = `${dir}/${file.path}`;
    if (rootLayer.endsWith('.usda') && pkg === 'none') {
      const text = new TextDecoder().decode(bytes);
      assert.ok(text.includes('def DomeLight "Dome"'), 'usda defines the DomeLight');
      assert.ok(text.includes('@./env.hdr@'), `usda keeps the texture relative to the layer:\n${text}`);
    }
    if (pkg === 'usdz') {
      assert.ok(new TextDecoder('latin1').decode(bytes).includes('env.hdr'), 'usdz packages env.hdr');
    }
    try {
      Module.OpenStage(stagePath, true);
      const attrs = Module.GetPrimAttributes(stagePath, domePath);
      const byName = new Map();
      for (let i = 0; i < attrs.length; i++) byName.set(attrs[i].name, attrs[i]);
      assert.equal(byName.get('inputs:intensity')?.value, '2.5');
      assert.equal(byName.get('inputs:texture:format')?.value, 'latlong');
      assert.ok(String(byName.get('inputs:texture:file')?.value).includes('env.hdr'));
      near(numbers(byName.get('inputs:color')?.value), [1, 0.5, 0.25], 'color');
      assert.equal(byName.get('playground:note')?.value, 'custom attribute');
      assert.equal(byName.get('inputs:normalize')?.isAuthored, false, 'mismatched type not authored');
      near(numbers(byName.get('xformOp:transform')?.value), matrix, 'rotation matrix');
      const env = Module.ExtractStageEnvironment(stagePath);
      assert.ok(env, `${file.path}: dome environment found`);
      assert.equal(env.sourcePath, domePath);
      assert.equal(env.texture?.data?.byteLength, hdr.byteLength, `${file.path}: texture bytes resolve`);
      summary[`${file.path} (${materialMode})`] = {
        bytes: bytes.byteLength,
        textureFile: byName.get('inputs:texture:file')?.value,
        intensity: env.intensity,
        textureBytes: env.texture.data.byteLength,
        warnings: warnings.length,
      };
    } finally {
      try { Module.CloseStage(stagePath); } catch {}
    }
  }
  console.log(JSON.stringify(summary, null, 2));
} finally {
  try { Module.FS_unlink('/export-dome/env.hdr'); } catch {}
}
