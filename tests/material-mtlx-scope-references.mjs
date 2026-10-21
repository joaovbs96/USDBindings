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

// A Scope with one .mtlx reference per material: each material must resolve
// to the file that defines it, not to the Scope's first reference.
const name = 'material-mtlx-scope-references';
const stagePath = `/${name}.usda`;
const mtlxFiles = ['body', 'cloth'].map((part) => `${name}/${part}/material.mtlx`);
try {
  Module.InitializeRuntime();
  Module.FS_createDataFile('/', stagePath.slice(1),
    fs.readFileSync(path.join(import.meta.dirname, `${name}.usda`)), true, true, true);
  for (const rel of mtlxFiles) {
    const dir = path.posix.dirname(rel);
    Module.FS_createPath('/', dir, true, true);
    Module.FS_createDataFile(`/${dir}`, 'material.mtlx',
      fs.readFileSync(path.join(import.meta.dirname, rel)), true, true, true);
  }
  Module.OpenStage(stagePath, true);
  const payloads = Module.ExtractMaterialPayloads(stagePath);
  const byPath = new Map();
  for (let i = 0; i < payloads.length; i++) byPath.set(payloads[i].path, payloads[i].material);

  const expectations = [
    ['/root/Materials/MAT_body', 'body', 'MAT_body'],
    ['/root/Materials/MAT_cloth', 'cloth', 'MAT_cloth'],
    ['/root/Direct/ClothDirect', 'cloth', 'ClothDirect'],
  ];
  const resolved = {};
  for (const [materialPath, part, materialName] of expectations) {
    const materialX = byPath.get(materialPath)?.materialX;
    assert.ok(materialX, `${materialPath} should carry a MaterialX source (payloads: ${[...byPath.keys()].join(', ')})`);
    const source = String(materialX.path);
    assert.ok(source.endsWith(`/${part}/material.mtlx`),
      `${materialPath} must resolve to ${part}/material.mtlx, got ${source}`);
    assert.equal(materialX.materialName, materialName);
    const xml = new TextDecoder().decode(materialX.data);
    assert.ok(xml.includes(`name="SR_${part}"`), `${materialPath} carries the ${part} document`);
    resolved[materialPath] = source;
  }
  console.log(JSON.stringify({ resolved }, null, 2));
} finally {
  try { Module.CloseStage(stagePath); } catch {}
}
