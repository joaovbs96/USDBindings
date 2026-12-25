#!/usr/bin/env python3
"""
Build the OpenUSD + MaterialX WASM SDK and the usd-wg-webview bindings from the
pinned submodules in external/.

    git submodule update --init --recursive
    source /path/to/emsdk/emsdk_env.sh      # emsdk_env.bat on Windows
    python3 build.py --root ~/usdwasm

Produces <root>/out/usdWebViewBindingsModule.{js,wasm}.

Resumable: each phase writes a marker and is skipped on re-run. Use --force
<phase> or --clean to redo work.

Why this is not just `build_usd.py --build-target wasm`:
  build_usd.py force-disables MaterialX for wasm targets
  (buildMaterialX = args.build_materialx and not targetWasm) because its own
  MaterialX installer has no wasm branch and builds shared libraries. OpenUSD
  itself has no emscripten guard on MaterialX, so we build MaterialX statically
  ourselves and re-enable the flag through --build-args, whose values land after
  the hardcoded -DPXR_ENABLE_MATERIALX_SUPPORT=OFF on the same cmake line.
"""

import argparse
import ast
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent
PATCHES = REPO / "patches"
SUBMODULES = {
    "openusd": REPO / "external" / "openusd",
    "materialx": REPO / "external" / "materialx",
    "webview": REPO / "external" / "usd-wg-webview",
}

PHASES = ("materialx", "usd", "bindings")
# Functions whose text defines how the SDK is built, hashed into the CI cache
# key. Editing the bindings phase must not invalidate a cached SDK, and editing
# the SDK phase must not silently reuse one built with different flags.
SDK_KEY_FUNCS = ("_neutralize_x11_dependency", "_teach_hgi_about_wasm",
                 "_shrink_path_pool_regions", "build_materialx", "build_usd")
UPSTREAM_WASM_BYTES = 19733084  # what usd-wg-webview ships, for comparison
IS_WINDOWS = platform.system() == "Windows"


class Ctx:
    def __init__(self, args):
        self.root = Path(args.root).expanduser().resolve()
        self.build = self.root / "build"
        self.install = self.root / "install"      # MaterialX AND USD land here
        self.out = self.root / "out"
        self.logs = self.root / "logs"
        self.markers = self.root / ".phases"
        self.jobs = args.jobs or os.cpu_count() or 4
        self.force = set(PHASES) if args.force_all else set(args.force or [])
        self.bindings_link_o0 = args.bindings_link_o0


def say(msg, kind="info"):
    print("%s %s" % ({"info": "==>", "warn": "!! ", "err": "XX ", "ok": " ok"}[kind], msg),
          flush=True)


def run(cmd, log_path, cwd=None):
    """Run a command, streaming to console and a log file. Raise on failure."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    printable = " ".join(str(c) for c in cmd)
    say(printable[:200] + ("..." if len(printable) > 200 else ""))
    with open(log_path, "a", encoding="utf-8", errors="replace") as log:
        log.write("\n$ %s\n" % printable)
        log.flush()
        proc = subprocess.Popen(
            cmd, cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1,
        )
        for line in proc.stdout:
            sys.stdout.write(line)
            log.write(line)
        proc.wait()
    if proc.returncode != 0:
        raise SystemExit("\nFAILED (exit %d): %s\nLog: %s"
                         % (proc.returncode, printable, log_path))


def which_or_die(tool, hint):
    """Resolve a tool to a full path. Windows CreateProcess does not apply
    PATHEXT, so a bare name like 'emcc' fails even when emcc.exe is on PATH."""
    resolved = shutil.which(tool)
    if not resolved:
        raise SystemExit("Missing '%s' on PATH. %s" % (tool, hint))
    return resolved


def emsdk_hint():
    if IS_WINDOWS:
        return "Run emsdk_env.bat (the .sh variant no-ops outside a POSIX shell)."
    return "Run: source /path/to/emsdk/emsdk_env.sh"


def emcmake_cmd():
    """build_usd.py uses emcmake.bat on Windows and emcmake elsewhere. Resolved
    to a full path because CreateProcess ignores PATHEXT."""
    name = "emcmake.bat" if IS_WINDOWS else "emcmake"
    return shutil.which(name) or name


def check_prereqs():
    for name, path in SUBMODULES.items():
        if not any(path.iterdir()) if path.is_dir() else True:
            raise SystemExit(
                "Submodule '%s' is empty or missing at %s\n"
                "Run: git submodule update --init --recursive" % (name, path))
    which_or_die("git", "Install git.")
    which_or_die("cmake", "Install CMake 3.20+.")
    emcc = which_or_die("emcc", emsdk_hint())
    which_or_die("emcmake.bat" if IS_WINDOWS else "emcmake", emsdk_hint())
    if IS_WINDOWS:
        # build_usd.py defaults Windows wasm builds to Ninja and exits without it,
        # because the Visual Studio generator cannot build emscripten projects.
        # It also invokes emcmake.bat/emmake.bat literally, while current emsdk
        # ships only .exe launchers, so .bat shims must be on PATH ahead of them.
        which_or_die("ninja", "Windows wasm builds need Ninja on PATH.")
        say("Windows host: using emcmake.bat and the Ninja generator", "ok")
    ver = subprocess.run([emcc, "--version"], capture_output=True, text=True)
    blob = (ver.stdout or ver.stderr or "").strip()
    first = blob.splitlines()[0] if blob else "unknown"
    say("emcc: %s" % first, "ok")
    return first


def revisions():
    out = {}
    for name, path in SUBMODULES.items():
        try:
            sha = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                                 capture_output=True, text=True).stdout.strip()
            out[name] = sha[:12] or "unknown"
        except Exception:
            out[name] = "unknown"
    return out


def sdk_fingerprint():
    """Hash the SDK build logic together with the OpenUSD and MaterialX pins.
    The bindings phase is excluded on purpose, so iterating there keeps the
    cached SDK, while changing an SDK build flag invalidates it by itself."""
    src = Path(__file__).resolve().read_text(encoding="utf-8")
    tree = ast.parse(src)
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in SDK_KEY_FUNCS:
            found[node.name] = ast.get_source_segment(src, node) or ""
    missing = set(SDK_KEY_FUNCS) - set(found)
    if missing:
        raise SystemExit("SDK_KEY_FUNCS names functions that no longer exist: %s"
                         % ", ".join(sorted(missing)))
    revs = revisions()
    parts = [found[name] for name in sorted(found)]
    parts.append("openusd=" + revs["openusd"])
    parts.append("materialx=" + revs["materialx"])
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def done(ctx, phase):
    return (ctx.markers / phase).exists() and phase not in ctx.force


def mark(ctx, phase):
    ctx.markers.mkdir(parents=True, exist_ok=True)
    (ctx.markers / phase).write_text(time.strftime("%Y-%m-%d %H:%M:%S"))


def build_materialx(ctx):
    if done(ctx, "materialx"):
        say("materialx: already done, skipping", "ok")
        return
    bld = ctx.build / "materialx"
    # Static, shadergen only. build_usd.py's own installer forces SHARED_LIBS=ON,
    # which cannot link into a static wasm module: that is exactly why it refuses
    # to build MaterialX for wasm at all.
    run([emcmake_cmd(), "cmake", "-S", str(SUBMODULES["materialx"]), "-B", str(bld),
         "-DCMAKE_BUILD_TYPE=Release",
         "-DCMAKE_INSTALL_PREFIX=" + str(ctx.install),
         "-DMATERIALX_BUILD_SHARED_LIBS=OFF",
         "-DMATERIALX_BUILD_GEN_GLSL=ON",
         "-DMATERIALX_BUILD_RENDER=OFF",
         "-DMATERIALX_BUILD_VIEWER=OFF",
         "-DMATERIALX_BUILD_TESTS=OFF",
         "-DMATERIALX_BUILD_DOCS=OFF",
         "-DMATERIALX_BUILD_OIIO=OFF",
         "-DMATERIALX_BUILD_OCIO=OFF",
         "-DMATERIALX_BUILD_JS=OFF",
         "-DMATERIALX_BUILD_PYTHON=OFF"],
        ctx.logs / "materialx.log")
    run(["cmake", "--build", str(bld), "--target", "install", "-j", str(ctx.jobs)],
        ctx.logs / "materialx.log")
    cfg = ctx.install / "lib" / "cmake" / "MaterialX"
    if not cfg.exists():
        raise SystemExit("MaterialX installed but %s is missing." % cfg)
    say("MaterialX config at %s" % cfg, "ok")
    _neutralize_x11_dependency(cfg / "MaterialXConfig.cmake")
    mark(ctx, "materialx")


def _neutralize_x11_dependency(config_path):
    """MaterialX's config template guards X11 with `if(UNIX AND NOT APPLE)`, and
    the Emscripten toolchain sets UNIX=1, so every wasm build emits a config that
    hard-requires X11 and breaks find_package(MaterialX) off Linux."""
    if not config_path.exists():
        say("no MaterialXConfig.cmake to patch at %s" % config_path, "warn")
        return
    text = config_path.read_text(encoding="utf-8", errors="replace")
    needle = "if(UNIX AND NOT APPLE)"
    if needle not in text:
        say("MaterialXConfig.cmake has no X11 guard, nothing to patch", "ok")
        return
    # OpenUSD calls find_package(MaterialX REQUIRED) with no components, so the
    # RenderGlsl/OpenGL branch inside never runs. Only the X11 line blocks us.
    patched = text.replace(needle, "if(UNIX AND NOT APPLE AND NOT EMSCRIPTEN)", 1)
    config_path.write_text(patched, encoding="utf-8")
    say("patched MaterialXConfig.cmake to skip the X11 dependency under Emscripten", "ok")


def _teach_hgi_about_wasm(source_root):
    """hgi.cpp picks a default backend from ARCH_OS_LINUX/DARWIN/WINDOWS and hits
    "#error Unknown Platform" otherwise, but Emscripten defines ARCH_OS_WASM_VM.
    Its existing #else branch already yields "" and a null Hgi, which suits us."""
    path = source_root / "pxr" / "imaging" / "hgi" / "hgi.cpp"
    if not path.exists():
        raise SystemExit("expected %s: is the OpenUSD submodule checked out?" % path)
    text = path.read_text(encoding="utf-8", errors="replace")
    if "ARCH_OS_WASM_VM" in text:
        say("hgi.cpp already knows about wasm, nothing to patch", "ok")
        return
    needle = '#elif defined(ARCH_OS_WINDOWS)\n            "HgiGL";\n        #else'
    if needle not in text:
        raise SystemExit("hgi.cpp platform dispatch is not shaped as expected, so "
                         "the OpenUSD pin has moved. Refusing to patch blindly.")
    # Nothing in this configuration calls it: every caller is hdSt/hdx test
    # support, which PXR_ENABLE_GL_SUPPORT=OFF excludes. It only has to compile.
    replacement = needle.replace(
        '        #else',
        '        #elif defined(ARCH_OS_WASM_VM)\n            "";\n        #else')
    path.write_text(text.replace(needle, replacement, 1), encoding="utf-8")
    say("patched hgi.cpp to accept ARCH_OS_WASM_VM as a platform", "ok")


def _shrink_path_pool_regions(source_root):
    """SdfPath reserves its node pools in regions of 2^(32 - regionBits) items.
    Emscripten backs a reservation with real memory, so the default 8 bits grow
    the heap far too much. 13 bits keep the same total capacity."""
    sdf = source_root / "pxr" / "usd" / "sdf"
    header = sdf / "path.h"
    source = sdf / "pathNode.cpp"
    literal = "/*regionBits=*/8"
    anchor = "using Sdf_PathPrimPartPool = Sdf_Pool<"
    constant = """#ifdef ARCH_OS_WASM_VM
static constexpr unsigned Sdf_PathPoolRegionBits = 13;
#else
static constexpr unsigned Sdf_PathPoolRegionBits = 8;
#endif

"""
    for path in (header, source):
        if not path.exists():
            raise SystemExit("expected %s: is the OpenUSD submodule checked out?" % path)
        text = path.read_text(encoding="utf-8", errors="replace")
        if "Sdf_PathPoolRegionBits" in text:
            say("%s already sizes its pool regions for wasm" % path.name, "ok")
            continue
        if text.count(literal) != 2 or (path == header and text.count(anchor) != 1):
            raise SystemExit("%s does not declare its path pools as expected, so the "
                             "OpenUSD pin has moved. Refusing to patch blindly." % path.name)
        text = text.replace(literal, "Sdf_PathPoolRegionBits")
        if path == header:
            text = text.replace(anchor, constant + anchor)
        path.write_text(text, encoding="utf-8")
        say("patched %s to reserve path pools in small regions" % path.name, "ok")


def build_usd(ctx, with_materialx):
    if done(ctx, "usd"):
        say("usd: already done, skipping", "ok")
        return
    _teach_hgi_about_wasm(SUBMODULES["openusd"])
    _shrink_path_pool_regions(SUBMODULES["openusd"])
    script = SUBMODULES["openusd"] / "build_scripts" / "build_usd.py"
    # --imaging, NOT --usd-imaging: build_usd.py hard-rejects the literal string
    # "--usd-imaging" in sys.argv on wasm targets. --imaging escapes that guard
    # and still pulls OpenSubdiv into requiredDependencies, which a -D flag
    # cannot do. PXR_BUILD_USD_IMAGING is then forced back on below, where it is
    # only a -D flag with no dependencies attached.
    # --build-args takes nargs="*", so every value must ride on ONE occurrence.
    # Repeating the flag drops the earlier entries, which silently left
    # PXR_BUILD_USD_IMAGING and PXR_ENABLE_MATERIALX_SUPPORT at OFF.
    # GL off: garch has platform branches for APPLE/X11/WIN32 only, so under
    # Emscripten its source lists come out empty and the generate step dies on
    # "No SOURCES given to target: garch". Its own guard skips it when GL is off,
    # and glf, hgiGL, hdx and hdSt self-gate the same way. The libraries the
    # bindings link (hd, hdsi, hdGp, hdar, hgi, pxOsd, usdImaging,
    # usdSkelImaging) have no GL gate, so they still build.
    # OpenSubdiv must be static. build_usd.py passes -DBUILD_SHARED_LIB=OFF
    # (singular) which OpenSubdiv ignores, so it ships libosdCPU.so. A wasm
    # dylib on the link line makes emcc default MAIN_MODULE=2, and the module
    # then tries to fetch that .so at startup and dies on the 404.
    build_args = ["USD,-DPXR_BUILD_USD_IMAGING=ON",
                  "USD,-DPXR_ENABLE_GL_SUPPORT=OFF",
                  "OpenSubdiv,-DBUILD_SHARED_LIBS=OFF"]
    if with_materialx:
        # MaterialX installs into the same prefix build_usd.py passes as
        # CMAKE_FIND_ROOT_PATH for wasm, so find_package resolves under the
        # emscripten toolchain's restricted lookup. MaterialX_DIR is explicit too.
        mtlx_cfg = ctx.install / "lib" / "cmake" / "MaterialX"
        build_args += ["USD,-DPXR_ENABLE_MATERIALX_SUPPORT=ON",
                       "USD,-DMaterialX_DIR=" + mtlx_cfg.as_posix()]
    cmd = [sys.executable, str(script),
           "--build-target", "wasm",
           "--imaging",
           "--no-tests", "--no-examples", "--no-tutorials", "--no-docs",
           "--build-args"] + build_args
    cmd += ["-j", str(ctx.jobs), str(ctx.install)]
    t0 = time.time()
    run(cmd, ctx.logs / "usd.log")
    say("USD wasm build: %.1f min" % ((time.time() - t0) / 60.0), "ok")
    if with_materialx:
        if (ctx.install / "lib" / "libusd_usdMtlx.a").exists():
            say("libusd_usdMtlx.a present: MaterialX support is in", "ok")
        else:
            say("libusd_usdMtlx.a NOT built: MaterialX did not land. Check the "
                "'MaterialX support' line in logs/usd.log.", "warn")
    mark(ctx, "usd")


def _add_geomprop_streams(source_root):
    """Teach the draw path to emit every primvar a geompropvalue node may read.

    Upstream expands only st and normals, so procedural MaterialX materials bind
    zeros for their other streams. Their own _ExpandPrimvarToCorners already
    handles all four interpolation modes but indexes v[c], so it cannot
    instantiate on float; most geomprop streams are float. A scalar sibling is
    added beside it, then a loop emits entry.geomprops."""
    path = source_root / "native" / "usd-webview-bindings" / "src" / "unifiedDriver.cpp"
    if not path.exists():
        raise SystemExit("expected %s: is the webview submodule checked out?" % path)
    text = path.read_text(encoding="utf-8", errors="replace")
    if "_ExpandScalarPrimvarToCorners" in text:
        say("unifiedDriver.cpp already emits geomprops, nothing to patch", "ok")
        return

    helper_anchor = ("    template <typename VecType>\n"
                     "    bool _ExpandFlattenedFaceVaryingPrimvarToCorners(")
    uv_anchor = ('            entry.set("uvs", _Float32Array(uvs));\n'
                 "        }\n")
    for label, anchor in (("scalar helper", helper_anchor), ("geomprop loop", uv_anchor)):
        if text.count(anchor) != 1:
            raise SystemExit(
                "unifiedDriver.cpp %s anchor matched %d times, expected 1: the "
                "webview pin has moved. Refusing to patch blindly."
                % (label, text.count(anchor)))

    helper = (PATCHES / "expand-float-primvar.cpp.in").read_text(encoding="utf-8")
    loop = (PATCHES / "emit-geomprops.cpp.in").read_text(encoding="utf-8")
    text = text.replace(helper_anchor, helper + helper_anchor, 1)
    text = text.replace(uv_anchor, uv_anchor + loop, 1)
    path.write_text(text, encoding="utf-8")
    say("patched unifiedDriver.cpp to emit geomprop primvar streams", "ok")


def _resolve_material_interface_values(source_root):
    """Preserve authored values forwarded through MaterialX interface inputs.

    The inline MaterialX builder previously followed connections only to shader
    prims. A shader input connected to a Material or NodeGraph interface input
    therefore disappeared from the generated XML, even when that interface
    input had an authored value. Use OpenUSD's shading-network resolver so
    nested interface forwarding, cycles, and invalid sources follow the same
    rules as the rest of USD.
    """
    path = source_root / "native" / "usd-webview-bindings" / "src" / "materials.cpp"
    if not path.exists():
        raise SystemExit("expected %s: is the webview submodule checked out?" % path)
    text = path.read_text(encoding="utf-8", errors="replace")
    marker = "Resolve through Material and NodeGraph interface inputs"
    if marker in text:
        say("materials.cpp already resolves MaterialX interface values, nothing to patch", "ok")
        return

    start_anchor = "    SdfPathVector connections;\n"
    end_anchor = "\n    if (!hasPayload) {\n"
    function_start = text.find("void\n_AppendMtlxInputXml(")
    if function_start < 0:
        raise SystemExit("materials.cpp has no _AppendMtlxInputXml function")
    start = text.find(start_anchor, function_start)
    end = text.find(end_anchor, start)
    if start < 0 or end < 0 or text.find(start_anchor, start + 1, end) >= 0:
        raise SystemExit(
            "materials.cpp MaterialX input anchors are not shaped as expected: "
            "the webview pin has moved. Refusing to patch blindly.")
    replacement = (PATCHES / "emit-material-interface-values.cpp.in").read_text(
        encoding="utf-8")
    path.write_text(text[:start] + replacement + text[end:], encoding="utf-8")
    say("patched materials.cpp to preserve MaterialX interface input values", "ok")


def _evaluate_material_values_at_stage_start(source_root):
    """Evaluate inline MaterialX literal inputs at the stage start time."""
    path = source_root / "native" / "usd-webview-bindings" / "src" / "materials.cpp"
    if not path.exists():
        raise SystemExit("expected %s: is the webview submodule checked out?" % path)
    text = path.read_text(encoding="utf-8", errors="replace")
    marker = "Evaluate authored material values at the same stage start time"
    if marker in text:
        say("materials.cpp already evaluates material values at stage start", "ok")
        return
    old = ("            VtValue value;\n"
           "            if (valueAttr.Get(&value) && !value.IsEmpty()) {\n")
    function_start = text.find("void\n_AppendMtlxInputXml(")
    function_end = text.find("\n    if (!hasPayload) {", function_start)
    start = text.find(old, function_start, function_end)
    if function_start < 0 or function_end < 0 or start < 0:
        raise SystemExit(
            "materials.cpp value-time anchors moved. Refusing to patch blindly.")
    replacement = (PATCHES / "evaluate-material-values-at-stage-start.cpp.in").read_text(
        encoding="utf-8")
    path.write_text(
        text[:start] + replacement + text[start + len(old):], encoding="utf-8")
    say("patched materials.cpp to evaluate material values at stage start", "ok")

def _preserve_material_texcoords(source_root):
    """Keep authored MaterialX texcoord values and connections in inline XML."""
    path = source_root / "native" / "usd-webview-bindings" / "src" / "materials.cpp"
    if not path.exists():
        raise SystemExit("expected %s: is the webview submodule checked out?" % path)
    text = path.read_text(encoding="utf-8", errors="replace")
    marker = "Preserve explicit texcoord values and connections"
    if marker in text:
        say("materials.cpp already preserves explicit texcoord inputs", "ok")
        return
    old = ("    if (inputName == \"texcoord\") {\n"
           "        return;\n"
           "    }\n")
    function_start = text.find("void\n_AppendMtlxInputXml(")
    function_end = text.find("\n    const std::string inputType", function_start)
    start = text.find(old, function_start, function_end)
    if function_start < 0 or function_end < 0 or start < 0:
        raise SystemExit(
            "materials.cpp texcoord anchors moved. Refusing to patch blindly.")
    replacement = (PATCHES / "preserve-material-texcoord.cpp.in").read_text(
        encoding="utf-8")
    path.write_text(
        text[:start] + replacement + text[start + len(old):], encoding="utf-8")
    say("patched materials.cpp to preserve explicit MaterialX texcoords", "ok")


def _emit_material_displacement_terminal(source_root):
    """Preserve an authored MaterialX displacement terminal in inline XML."""
    path = source_root / "native" / "usd-webview-bindings" / "src" / "materials.cpp"
    if not path.exists():
        raise SystemExit("expected %s: is the webview submodule checked out?" % path)
    text = path.read_text(encoding="utf-8", errors="replace")
    marker = "Preserve the authored MaterialX terminal instead of guessing"
    if marker in text:
        say("materials.cpp already emits MaterialX displacement terminals", "ok")
        return

    helper_start = text.find("UsdPrim\n_FindInlineMaterialXSurfaceShaderPrim(")
    helper_end = text.find("\nstd::string\n_InlineMaterialXPath(", helper_start)
    if helper_start < 0 or helper_end < 0:
        raise SystemExit(
            "materials.cpp terminal-discovery anchors moved. Refusing to patch blindly.")
    helper = (PATCHES / "emit-material-displacement-terminal.cpp.in").read_text(
        encoding="utf-8")
    text = text[:helper_start] + helper + text[helper_end:]

    old_type = '            outputType = category == "standard_surface" ? "surfaceshader" : "float";\n'
    new_type = (
        '            outputType = category == "standard_surface" ? "surfaceshader"\n'
        '                : category == "displacement" ? "displacementshader"\n'
        '                : "float";\n')
    if text.count(old_type) != 1:
        raise SystemExit(
            "materials.cpp shader-output type anchor moved. Refusing to patch blindly.")
    text = text.replace(old_type, new_type, 1)

    old_terminal = (
        "    UsdPrim surfaceShader = _FindInlineMaterialXSurfaceShaderPrim(materialPrim);\n"
        "    if (!surfaceShader) {\n"
        "        return emscripten::val::undefined();\n"
        "    }\n")
    new_terminal = old_terminal + (
        "    const UsdPrim displacementShader =\n"
        "        _FindInlineMaterialXDisplacementShaderPrim(materialPrim);\n")
    if text.count(old_terminal) != 1:
        raise SystemExit(
            "materials.cpp inline-material terminal anchor moved. Refusing to patch blindly.")
    text = text.replace(old_terminal, new_terminal, 1)

    old_material = (
        '    xml << "    <input name=\\"surfaceshader\\" type=\\"surfaceshader\\" nodename=\\""\n'
        '        << _XmlEscape(surfaceShader.GetName().GetString()) << "\\" />\\n";\n'
        '    xml << "  </surfacematerial>\\n";\n')
    new_material = (
        '    xml << "    <input name=\\"surfaceshader\\" type=\\"surfaceshader\\" nodename=\\""\n'
        '        << _XmlEscape(surfaceShader.GetName().GetString()) << "\\" />\\n";\n'
        '    if (displacementShader) {\n'
        '        xml << "    <input name=\\"displacementshader\\" type=\\"displacementshader\\" nodename=\\""\n'
        '            << _XmlEscape(displacementShader.GetName().GetString()) << "\\" />\\n";\n'
        '    }\n'
        '    xml << "  </surfacematerial>\\n";\n')
    if text.count(old_material) != 1:
        raise SystemExit(
            "materials.cpp surfacematerial anchor moved. Refusing to patch blindly.")
    text = text.replace(old_material, new_material, 1)
    path.write_text(text, encoding="utf-8")
    say("patched materials.cpp to emit authored MaterialX displacement terminals", "ok")

def _prefer_material_own_mtlx_reference(source_root):
    """Resolve a material's .mtlx source from the arc that defines the prim."""
    path = source_root / "native" / "usd-webview-bindings" / "src" / "materials.cpp"
    if not path.exists():
        raise SystemExit("expected %s: is the webview submodule checked out?" % path)
    text = path.read_text(encoding="utf-8", errors="replace")
    marker = "Prefer the .mtlx arc whose layer really contributes this material prim"
    if marker in text:
        say("materials.cpp already prefers the material's own .mtlx arc", "ok")
        return
    start_anchor = "bool\n_GetMaterialXReferenceForMaterialPrim(\n"
    end_anchor = "\nstd::string\n_XmlEscape("
    start = text.find(start_anchor)
    end = text.find(end_anchor, start)
    if (text.count(start_anchor) != 1 or end < 0
            or "GetPrimStack()" not in text[start:end]):
        raise SystemExit(
            "materials.cpp MaterialX reference lookup anchors moved. "
            "Refusing to patch blindly.")
    replacement = (PATCHES / "material-mtlx-reference-lookup.cpp.in").read_text(
        encoding="utf-8")
    path.write_text(text[:start] + replacement + text[end:], encoding="utf-8")
    say("patched materials.cpp to prefer each material's own .mtlx arc", "ok")

def _emit_time_sampled_scene_transforms(source_root):
    """Include evaluated Camera and LightAPI transforms in the generic stream."""
    src = source_root / "native" / "usd-webview-bindings" / "src"
    header_path = src / "webviewCommon.h"
    source_path = src / "stageApi.cpp"
    if not header_path.exists() or not source_path.exists():
        raise SystemExit("expected native webview sources: is the submodule checked out?")

    header = header_path.read_text(encoding="utf-8", errors="replace")
    camera_include = '#include "pxr/usd/usdGeom/camera.h"\n'
    if camera_include not in header:
        include_anchor = '#include "pxr/usd/usdGeom/mesh.h"\n'
        if header.count(include_anchor) != 1:
            raise SystemExit(
                "webviewCommon.h mesh include anchor moved. Refusing to patch blindly.")
        header_path.write_text(
            header.replace(include_anchor, camera_include + include_anchor, 1),
            encoding="utf-8")

    text = source_path.read_text(encoding="utf-8", errors="replace")
    marker = "whose evaluated world transforms are consumed"
    if marker in text:
        say("stageApi.cpp already emits time-sampled scene transforms", "ok")
        return
    function_start = text.find("ExtractTransformsAtTime(")
    function_end = text.find("\nemscripten::val\nGetSceneGraph(", function_start)
    old = ("        if (!prim.IsA<UsdGeomMesh>()) {\n"
           "            continue;\n"
           "        }\n")
    start = text.find(old, function_start, function_end)
    if function_start < 0 or function_end < 0 or start < 0:
        raise SystemExit(
            "stageApi.cpp transform anchors moved. Refusing to patch blindly.")
    replacement = (PATCHES / "emit-scene-transforms.cpp.in").read_text(
        encoding="utf-8")
    source_path.write_text(
        text[:start] + replacement + text[start + len(old):], encoding="utf-8")
    say("patched stageApi.cpp to emit time-sampled camera and light transforms", "ok")

def _add_stage_exporter(source_root):
    """Add stageExport.cpp (ExportStage) to the bindings sources and registry.

    The source is copied verbatim from patches/stage-export.cpp.in; the CMake
    source list and EMBIND registration each get one anchored insertion."""
    native = source_root / "native" / "usd-webview-bindings"
    src = native / "src"
    cmake_path = native / "CMakeLists.txt"
    bindings_path = src / "bindings.cpp"
    if not cmake_path.exists() or not bindings_path.exists():
        raise SystemExit("expected native webview sources: is the submodule checked out?")

    template = (PATCHES / "stage-export.cpp.in").read_text(encoding="utf-8")
    target = src / "stageExport.cpp"
    if not target.exists() or target.read_text(encoding="utf-8") != template:
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(template)
        say("wrote bindings src/stageExport.cpp from the exporter template", "ok")

    cmake = cmake_path.read_text(encoding="utf-8", errors="replace")
    if "src/stageExport.cpp" not in cmake:
        anchor = "    src/stageApi.cpp\n"
        if cmake.count(anchor) != 1:
            raise SystemExit(
                "bindings CMake source-list anchor matched %d times, expected 1: "
                "the webview pin has moved. Refusing to patch blindly."
                % cmake.count(anchor))
        cmake = cmake.replace(anchor, "    src/stageExport.cpp\n" + anchor, 1)
        cmake_path.write_text(cmake, encoding="utf-8")
        say("added src/stageExport.cpp to the bindings sources", "ok")

    text = bindings_path.read_text(encoding="utf-8", errors="replace")
    decl_anchor = "using namespace usdwebview;\n"
    reg_anchor = ('    emscripten::function("ExtractGaussianSplats", '
                  "&ExtractGaussianSplats);\n")
    # GetBindingsCapabilities lets JS feature-detect our patches cheaply.
    exports = (("ExportStage", "emscripten::val ExportStage(emscripten::val spec);"),
               ("GetBindingsCapabilities", "emscripten::val GetBindingsCapabilities();"))
    for name, signature in exports:
        if '"%s"' % name in text:
            say("bindings.cpp already registers %s" % name, "ok")
            continue
        for label, anchor in (("namespace", decl_anchor), ("registration", reg_anchor)):
            if text.count(anchor) != 1:
                raise SystemExit(
                    "bindings.cpp %s anchor matched %d times, expected 1: the webview "
                    "pin has moved. Refusing to patch blindly." % (label, text.count(anchor)))
        decl = "namespace usdwebview {\n%s\n}\n\n" % signature
        text = text.replace(decl_anchor, decl + decl_anchor, 1)
        text = text.replace(
            reg_anchor,
            reg_anchor + '    emscripten::function("%s", &%s);\n' % (name, name), 1)
        say("registered %s in bindings.cpp" % name, "ok")
    bindings_path.write_text(text, encoding="utf-8")


def _configure_bindings_link(source_root):
    """Keep the wasm bindings link static, expose its final optimization, and
    raise the wasm32 memory ceiling to 4 GiB (never MEMORY64)."""
    path = source_root / "native" / "usd-webview-bindings" / "CMakeLists.txt"
    if not path.exists():
        raise SystemExit("expected %s: is the webview submodule checked out?" % path)
    text = path.read_text(encoding="utf-8", errors="replace")
    marker = "USD_WEBVIEW_LINK_OPTIMIZATION"
    if marker in text:
        say("bindings CMake link policy already patched", "ok")
        return
    tbb_block = ("if(TARGET TBB::tbb)\n"
                 "    get_target_property(_usd_webview_tbb_location TBB::tbb IMPORTED_LOCATION)\n"
                 "    if(NOT _usd_webview_tbb_location)\n"
                 "        set_target_properties(TBB::tbb PROPERTIES\n"
                 "            IMPORTED_LOCATION \"${pxr_DIR}/lib/libtbb.a\"\n"
                 "            INTERFACE_INCLUDE_DIRECTORIES \"${pxr_DIR}/include\"\n"
                 "        )\n"
                 "    endif()\n"
                 "endif()\n")
    optimization = "    -O2\n"
    if text.count(tbb_block) != 1 or text.count(optimization) != 1:
        raise SystemExit(
            "bindings CMake link anchors moved. Refusing to patch blindly.")
    if "MEMORY64" in text:
        raise SystemExit(
            "bindings CMake mentions MEMORY64: this build is wasm32 only. "
            "Refusing to patch blindly.")
    policy = (PATCHES / "configure-bindings-link.cmake.in").read_text(
        encoding="utf-8")
    text = text.replace(tbb_block, tbb_block + "\n" + policy, 1)
    text = text.replace(
        optimization,
        "    ${USD_WEBVIEW_LINK_OPTIMIZATION}\n"
        '    "SHELL:-sMAXIMUM_MEMORY=${USD_WEBVIEW_MAXIMUM_MEMORY}"\n', 1)
    path.write_text(text, encoding="utf-8")
    say("patched bindings CMake for static OpenSubdiv and configurable link optimization", "ok")


def _prepare_windows_bindings_link_response(build_dir):
    """Move long Emscripten LINK_FLAGS into a response file on Windows."""
    if not IS_WINDOWS:
        return
    ninja_path = build_dir / "build.ninja"
    if not ninja_path.exists():
        raise SystemExit("bindings configure did not create %s" % ninja_path)
    text = ninja_path.read_text(encoding="utf-8", errors="replace")
    target = "build usdWebViewBindingsModule.js: CXX_EXECUTABLE_LINKER_"
    target_start = text.find(target)
    target_end = text.find("\n\n", target_start)
    if target_start < 0 or target_end < 0:
        raise SystemExit("bindings Ninja target not found; refusing to patch blindly")
    prefix = "  LINK_FLAGS = "
    line_start = text.find(prefix, target_start, target_end)
    line_end = text.find("\n", line_start, target_end)
    if line_start < 0 or line_end < 0:
        raise SystemExit("bindings Ninja LINK_FLAGS not found; refusing to patch blindly")
    flags = text[line_start + len(prefix):line_end]
    response_name = "usdWebViewBindingsModule-link-options.rsp"
    if flags == "@" + response_name:
        say("Windows bindings link response file already prepared", "ok")
        return
    if not flags.strip() or "$" in flags:
        raise SystemExit(
            "bindings Ninja LINK_FLAGS are empty or escaped; refusing to write an unsafe response file")
    (build_dir / response_name).write_text(flags + "\n", encoding="utf-8")
    text = text[:line_start] + prefix + "@" + response_name + text[line_end:]
    ninja_path.write_text(text, encoding="utf-8")
    say("moved Windows bindings link options into %s" % response_name, "ok")

def build_bindings(ctx):
    if done(ctx, "bindings"):
        say("bindings: already done, skipping", "ok")
        return
    # The bindings compile against these headers: a cached SDK skips build_usd,
    # which patches them, and the two halves then no longer match.
    _shrink_path_pool_regions(SUBMODULES["openusd"])
    _add_geomprop_streams(SUBMODULES["webview"])
    _resolve_material_interface_values(SUBMODULES["webview"])
    _evaluate_material_values_at_stage_start(SUBMODULES["webview"])
    _preserve_material_texcoords(SUBMODULES["webview"])
    _emit_material_displacement_terminal(SUBMODULES["webview"])
    _prefer_material_own_mtlx_reference(SUBMODULES["webview"])
    _emit_time_sampled_scene_transforms(SUBMODULES["webview"])
    _add_stage_exporter(SUBMODULES["webview"])
    _configure_bindings_link(SUBMODULES["webview"])
    src = SUBMODULES["webview"] / "native" / "usd-webview-bindings"
    bld = ctx.build / "bindings"
    # USD_WEBVIEW_OPENUSD_SOURCE_DIR must be overridden: upstream defaults it to a
    # path on the maintainer's machine. It needs the OpenUSD *source* tree, for
    # private headers the wasm SDK does not install (e.g. sdf/usdzResolver.h).
    configure = [emcmake_cmd(), "cmake"]
    if IS_WINDOWS:
        configure.extend(["-G", "Ninja"])
    configure.extend([
        "-S", src.as_posix(), "-B", bld.as_posix(),
        "-DCMAKE_BUILD_TYPE=Release",
        "-Dpxr_DIR=" + ctx.install.as_posix(),
        "-DTBB_DIR=" + (ctx.install / "lib" / "cmake" / "TBB").as_posix(),
        # CMake stringifies these cache values into generated files. Forward
        # slashes avoid Windows paths such as C:\Users becoming escape sequences.
        "-DCMAKE_FIND_ROOT_PATH=" + ctx.install.as_posix(),
        "-DCMAKE_PREFIX_PATH=" + ctx.install.as_posix(),
        "-DOpenSubdiv_DIR=" + (ctx.install / "lib" / "cmake" / "OpenSubdiv").as_posix(),
        "-DMaterialX_DIR=" + (ctx.install / "lib" / "cmake" / "MaterialX").as_posix(),
        "-DUSD_WEBVIEW_OPENUSD_SOURCE_DIR=" + SUBMODULES["openusd"].as_posix(),
        "-DCMAKE_INSTALL_PREFIX=" + ctx.out.as_posix(),
    ])
    configure.append(
        "-DUSD_WEBVIEW_LINK_OPTIMIZATION="
        + ("-O0" if ctx.bindings_link_o0 else "-O2"))
    run(configure, ctx.logs / "bindings.log")
    _prepare_windows_bindings_link_response(bld)
    t0 = time.time()
    run(["cmake", "--build", str(bld), "--target", "install", "-j", str(ctx.jobs)],
        ctx.logs / "bindings.log")
    say("bindings build: %.1f min" % ((time.time() - t0) / 60.0), "ok")
    mark(ctx, "bindings")


def report(ctx, emcc_ver, total_s):
    say("=" * 64)
    say("RESULT")
    wasm = ctx.out / "usdWebViewBindingsModule.wasm"
    glue = ctx.out / "usdWebViewBindingsModule.js"
    for f in (glue, wasm):
        print("   %-40s %s" % (f.name,
              "%d bytes" % f.stat().st_size if f.exists() else "MISSING"))
    if wasm.exists():
        print("   vs upstream %d bytes: %+d"
              % (UPSTREAM_WASM_BYTES, wasm.stat().st_size - UPSTREAM_WASM_BYTES))
    print("   MaterialX in USD:                        %s"
          % ("yes" if (ctx.install / "lib" / "libusd_usdMtlx.a").exists() else "no"))
    print("   emcc:                                    %s" % emcc_ver)
    for name, sha in revisions().items():
        print("   %-40s %s" % (name, sha))
    print("   total wall clock:                        %.1f min" % (total_s / 60.0))
    try:
        size = sum(f.stat().st_size for f in ctx.root.rglob("*") if f.is_file())
        print("   tree size:                               %.1f GB" % (size / 1e9))
        print("   disk free:                               %.1f GB"
              % (shutil.disk_usage(str(ctx.root)).free / 1e9))
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser(
        description="Build the OpenUSD + MaterialX WASM SDK and the usd-wg-webview bindings.")
    # Avoid any root whose path contains a backslash escape sequence such as \U:
    # OpenUSD's cmake macros stringify INCLUDE_DIRS and CMake then rejects it
    # with "Invalid character escape". C:\Users\... is exactly such a path.
    ap.add_argument("--root", default="~/usdwasm", help="working directory (default: ~/usdwasm)")
    ap.add_argument("-j", "--jobs", type=int, default=None, help="parallel jobs")
    ap.add_argument("--force", action="append", choices=PHASES, help="redo a phase (repeatable)")
    ap.add_argument("--force-all", action="store_true", help="redo every phase")
    ap.add_argument("--clean", action="store_true", help="delete build/, out/ and markers first")
    ap.add_argument("--skip-materialx", action="store_true",
                    help="build USD without MaterialX (breaks .mtlx layer references)")
    ap.add_argument("--sdk-fingerprint", action="store_true",
                    help="print a hash of the SDK build inputs and exit (for CI cache keys)")
    ap.add_argument("--bindings-link-o0", action="store_true",
                    help="link bindings at O0 to bypass a local wasm-opt crash")
    args = ap.parse_args()

    # Before check_prereqs: CI computes the cache key long before emsdk exists.
    if args.sdk_fingerprint:
        print(sdk_fingerprint())
        return

    ctx = Ctx(args)
    emcc_ver = check_prereqs()
    ctx.root.mkdir(parents=True, exist_ok=True)
    if args.clean:
        for d in (ctx.build, ctx.out, ctx.markers):
            if d.exists():
                shutil.rmtree(d)
        say("cleaned build/, out/, markers", "ok")

    say("root: %s   jobs: %d" % (ctx.root, ctx.jobs))
    for name, sha in revisions().items():
        say("%-16s %s" % (name, sha))
    t0 = time.time()
    if args.skip_materialx:
        say("skipping MaterialX: .mtlx layer references will not compose", "warn")
        mark(ctx, "materialx")
    else:
        build_materialx(ctx)
    build_usd(ctx, with_materialx=not args.skip_materialx)
    build_bindings(ctx)
    report(ctx, emcc_ver, time.time() - t0)


if __name__ == "__main__":
    main()
