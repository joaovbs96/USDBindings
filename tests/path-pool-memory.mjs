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

const MB = 1024 * 1024;
// Fails if the path pools reserve their upstream region size.
const SMALL_STAGE_LIMIT = 300 * MB;
// More than one pool region of prim paths and of property paths (2^19 each).
const PATHS = 600000;

const wasm = new Uint8Array(fs.readFileSync(wasmPath));
const factory = (await import(pathToFileURL(jsPath).href)).default;
let memory = null;
const Module = await factory({
  instantiateWasm(imports, receiveInstance) {
    const find = (object) => Object.values(object).find((v) => v instanceof WebAssembly.Memory);
    WebAssembly.instantiate(wasm, imports).then(({ instance }) => {
      memory = find(instance.exports) || find(imports.env);
      receiveInstance(instance);
    });
    return {};
  },
});

const material = (name, value) => `
  def Material "${name}" {
    token outputs:mtlx:surface.connect = </Root/${name}/Surface.outputs:surface>
    def Shader "Surface" {
      uniform token info:id = "ND_standard_surface_surfaceshader"
      float inputs:base = ${value}
      token outputs:surface
    }
  }
  def Mesh "${name}Mesh" (prepend apiSchemas = ["MaterialBindingAPI"]) {
    int[] faceVertexCounts = [3]
    int[] faceVertexIndices = [0, 1, 2]
    point3f[] points = [(0, 0, 0), (1, 0, 0), (0, 1, 0)]
    rel material:binding = </Root/${name}>
  }`;
const stage = (body) => `#usda 1.0
(
  defaultPrim = "Root"
)
def Xform "Root" {${body}
}
`;
function open(name, text) {
  Module.FS_createDataFile('/', name, new TextEncoder().encode(text), true, true, true);
  Module.OpenStage('/' + name, true);
  return Module.ExtractMaterialPayloads('/' + name).map((payload) => (
    new TextDecoder().decode(payload.material.materialX.data)));
}
function close(name) {
  try { Module.CloseStage('/' + name); } catch {}
  try { Module.FS_unlink('/' + name); } catch {}
}

try {
  Module.InitializeRuntime();
  assert.equal(open('small.usda', stage(material('First', 0.25))).length, 1);
  const small = memory.buffer.byteLength;
  assert.ok(small < SMALL_STAGE_LIMIT, `a one-material stage grew the heap to ${Math.round(small / MB)} MB`);

  // Relationship targets create path nodes without the cost of prims.
  const targets = (suffix) => Array.from({ length: PATHS }, (_, i) => `</T/p${i}${suffix}>`).join(',\n');
  const filler = `
  custom rel prims = [${targets('')}]
  custom rel properties = [${targets('.v')}]`;
  // The materials on each side of the filler use paths from different regions.
  const documents = open('many.usda', stage(material('Before', 0.5) + filler + material('After', 0.75)));
  assert.equal(documents.length, 2, 'both materials should survive a stage that needs several regions');
  assert.ok(documents.some((xml) => xml.includes('0.5')));
  assert.ok(documents.some((xml) => xml.includes('0.75')));
  const large = memory.buffer.byteLength;

  close('many.usda');
  assert.equal(open('again.usda', stage(material('Again', 0.125))).length, 1, 'freed paths should be reusable');

  console.log(JSON.stringify({ smallStageMB: Math.round(small / MB), manyPathsMB: Math.round(large / MB) }, null, 2));
} finally {
  for (const name of ['small.usda', 'many.usda', 'again.usda']) close(name);
}
