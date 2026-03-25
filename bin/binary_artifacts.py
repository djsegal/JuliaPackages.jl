"""Read package-local JLL declarations without evaluating wrapper code."""
from collections import defaultdict
import fcntl
from hashlib import sha1
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tomllib

from storage_guard import STOP_AT


WRAPPERS = {
    "JLLWrappers": "692b3bcd-3c85-4b1f-b108-f13ce0eb3210",
    "LazyJLLWrappers": "21706172-204c-4d4f-5420-656854206f44",
}
PRODUCT = re.compile(r'^\s*JLLWrappers\.@declare_(library|executable|file)_product\(\s*([A-Za-z_][A-Za-z0-9_]*)\b')
WRAPPER = re.compile(r"src/wrappers/[^/]+\.jl")


def registry_label(package):
    if not package["name"].endswith("_jll"):
        return None
    for registration in package["registrations"]:
        registry = registration["registry"]
        matches = {name: sorted(key for key, values in registration.get("dependencies", {}).items()
                                if values.get(name) == uuid) for name, uuid in WRAPPERS.items()}
        matches = {name: ranges for name, ranges in matches.items() if ranges}
        if matches:
            return {
                "category": "Developer tools", "subcategory": "Binary artifacts",
                "confidence": "high", "method": "registry_structure",
                "source": registry["url"], "revision": registry["sha256"],
                "rationale": f'{package["name"]} has the JLL package suffix and declares ' + " and ".join(matches) + ".",
                "evidence": {"registry": registry["uuid"], "dependency_ranges": matches},
            }


def locator(path, content):
    return {"path": path, "blob": sha1(f"blob {len(content)}\0".encode() + content).hexdigest()}


def toml(content):
    try:
        return tomllib.loads(content.decode("utf-8-sig"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        return {}


def source_evidence(files, name, project):
    deps = project.get("deps", {})
    if not name.endswith("_jll"):
        return None
    declarations = defaultdict(list)
    wrappers = sorted(path for path in files if WRAPPER.fullmatch(path))
    module = f"src/{name}.jl"
    module_text = files.get(module, b"").decode("utf-8", errors="replace")
    manifest = files.get("JLL.toml", b"")
    builds = None
    if (deps.get("LazyJLLWrappers") == WRAPPERS["LazyJLLWrappers"]
            and re.search(r"^\s*using LazyJLLWrappers\s*$", module_text, re.M)
            and re.search(r"^\s*@generate_jll_from_toml\(\)\s*$", module_text, re.M)):
        builds = toml(manifest).get("builds")
    if isinstance(builds, list) and builds and all(isinstance(build, dict) for build in builds):
        packaging = "jll_manifest"
        source = locator("JLL.toml", manifest)
        text = manifest.decode("utf-8-sig")
        next_table = re.compile(r"^[ \t]*\[", re.M)
        product_lines = defaultdict(list)
        line, previous_end = 1, 0
        for header in re.finditer(r"^[ \t]*\[\[builds\.products\]\][ \t]*$", text, re.M):
            line += text.count("\n", previous_end, header.end())
            previous_end = header.end()
            following = next_table.search(text, previous_end)
            block = text[previous_end:following.start() if following else len(text)]
            product = toml(block.encode())
            kind, product_name = product.get("type"), product.get("name")
            if kind not in ("library", "executable", "file") or not isinstance(product_name, str):
                continue
            for offset, entry in enumerate(block.splitlines()):
                if re.match(r"^\s*name\s*=", entry):
                    product_lines[kind, product_name].append(line + offset)
        platforms = []
        for index, build in enumerate(builds):
            artifact = build.get("artifact")
            artifact = artifact if isinstance(artifact, dict) else {}
            if isinstance(build.get("platform"), str):
                platforms.append({"platform": build["platform"], "tree": artifact.get("treehash"),
                                  "downloads": artifact.get("download_sources", [])})
            products = build.get("products", [])
            for product in products if isinstance(products, list) else ():
                if not isinstance(product, dict):
                    continue
                key = (product.get("type"), product.get("name"))
                if isinstance(key[1], str) and key[0] in ("library", "executable", "file"):
                    declarations[key].append(index)
        common = [{"kind": kind, "name": symbol, "source": {**source, "line": product_lines[kind, symbol][0]}}
                  for (kind, symbol), indices in sorted(declarations.items())
                  if len(set(indices)) == len(builds) and product_lines[kind, symbol]]
    elif deps.get("JLLWrappers") == WRAPPERS["JLLWrappers"] and wrappers:
        packaging = "generated_wrappers"
        path = next((path for path in ("JuliaArtifacts.toml", "Artifacts.toml") if path in files), None)
        source = locator(path, files[path]) if path else None
        platforms = []
        for artifact, entries in toml(files.get(path, b"")).items():
            for entry in entries if isinstance(entries, list) else [entries]:
                if isinstance(entry, dict) and isinstance(entry.get("git-tree-sha1"), str):
                    platforms.append({"artifact": artifact, "tree": entry["git-tree-sha1"],
                                      "selectors": {key: value for key, value in entry.items() if isinstance(value, str)
                                                    and key != "git-tree-sha1"}, "downloads": entry.get("download", [])})
        for path in wrappers:
            source_file = locator(path, files[path])
            for line, text in enumerate(files[path].decode("utf-8", errors="replace").splitlines(), 1):
                if match := PRODUCT.match(text):
                    declarations[match.groups()].append({**source_file, "line": line})
        common = [{"kind": kind, "name": symbol, "source": locations[0]}
                  for (kind, symbol), locations in sorted(declarations.items())
                  if len({item["path"] for item in locations}) == len(wrappers)]
    else:
        return None
    return {"packaging": packaging, "common_products": common, "platform_source": source,
            "declared_platforms": platforms}


def normalize_platforms(releases, root):
    """Derive coordinates once per distinct declaration while preserving the original evidence."""
    def declaration(entry):
        return ("triplet", entry["platform"]) if "platform" in entry else (
            "selectors", *(f"{key}={value}" for key, value in sorted(entry.get("selectors", {}).items())))

    entries = [entry for group in releases.values() for release in group
               for entry in release.get("binary_artifacts", {}).get("declared_platforms", [])]
    if not entries:
        return
    parser = Path(__file__).with_name("artifact_platforms.jl")
    julia = root / "toolchains/bin/julia"
    if not julia.is_file():
        return
    if shutil.disk_usage(root).free < STOP_AT:
        raise OSError("Reached the catalog disk floor")
    cache_path = root / "maintenance/artifact-platforms.json"
    revision = sha1(parser.read_bytes() + str(julia.resolve()).encode()).hexdigest()
    cached = json.loads(cache_path.read_text()) if cache_path.is_file() else {}
    parsed = cached.get("platforms", {}) if cached.get("revision") == revision else {}
    keys = [(entry, "\t".join(declaration(entry))) for entry in entries]
    missing = sorted({key for _, key in keys if key not in parsed and all(c.isprintable() or c == "\t" for c in key)})
    if missing:
        with (root / "build-census/census.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            census = subprocess.run(["pgrep", "-x", "julia"], capture_output=True, text=True, check=False)
            if census.returncode not in (0, 1) or len(census.stdout.splitlines()) >= 2:
                raise RuntimeError("No guarded Julia slot for artifact platform projection")
            output = subprocess.run([julia, "--startup-file=no", "--threads=1", parser],
                                    input="\n".join(missing) + "\n", text=True, capture_output=True,
                                    check=True, timeout=30, cwd=root,
                                    env={**os.environ, "JULIA_DEPOT_PATH": str(root / "depot"),
                                         "JULIA_PKG_PRECOMPILE_AUTO": "0", "JULIA_PKG_GC_AUTO": "false"})
        lines = output.stdout.splitlines()
        if len(lines) != len(missing):
            raise ValueError("Artifact platform projection did not return one row per declaration")
        for key, line in zip(missing, lines):
            if line:
                triplet, *fields = line.split("\t")
                parsed[key] = {"triplet": triplet, "tags": dict(field.split("=", 1) for field in fields)}
            else:
                parsed[key] = None
        partial = cache_path.with_suffix(".partial")
        partial.write_text(json.dumps({"revision": revision, "platforms": parsed}, sort_keys=True) + "\n")
        partial.replace(cache_path)
    for entry, key in keys:
        if coordinates := parsed.get(key):
            entry["normalized_platform"] = coordinates
