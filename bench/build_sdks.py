# SPDX-License-Identifier: AGPL-3.0-or-later
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#
#    Copyright 2026 (c) Sterfive (Author: Etienne Rossignon)

"""Install pinned toolchains and build the optional server SDKs."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from common import sdk_workers as workers

ROOT = workers.ROOT
DOWNLOADS = ROOT / "deps/downloads"


def run(command: list[str], *, cwd: Path, env: dict[str, str], verbose: bool) -> None:
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=not verbose, text=True)
    if result.returncode:
        raise RuntimeError(f"{' '.join(command)} failed:\n{result.stdout or ''}{result.stderr or ''}")


def fetch(name: str, archive: str) -> Path:
    """Download one pinned archive once and verify it against its pin."""
    pin = workers.PINS[name]["archives"][archive]
    DOWNLOADS.mkdir(parents=True, exist_ok=True)
    target = DOWNLOADS / pin["url"].rsplit("/", 1)[1]
    if not target.is_file() or workers.file_hash(target) != pin["sha256"]:
        partial = target.with_suffix(target.suffix + ".part")
        with urllib.request.urlopen(pin["url"], timeout=300) as response, partial.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        if workers.file_hash(partial) != pin["sha256"]:
            partial.unlink()
            raise RuntimeError(f"{pin['url']} does not match its pinned SHA-256")
        partial.replace(target)
    return target


def unpack(name: str, archive: str) -> Path:
    """Extract a pinned tarball into its ``into`` folder, stripping the top directory."""
    pin = workers.PINS[name]["archives"][archive]
    destination = ROOT / pin["into"]
    stamp = destination / ".o6-sha256"
    if stamp.is_file() and stamp.read_text().strip() == pin["sha256"]:
        return destination
    source = fetch(name, archive)
    if destination.exists():
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        with tarfile.open(source) as bundle:
            bundle.extractall(tmp, filter="tar")
        (top,) = Path(tmp).iterdir()
        top.rename(destination)
    stamp.write_text(pin["sha256"] + "\n")
    return destination


def s2opc_prefix(name: str) -> Path:
    """Where this variant's mbedtls, expat and S2OPC static libraries are installed."""
    return ROOT / f"deps/{name}"


def s2opc_source(name: str, verbose: bool) -> Path:
    """The S2OPC Toolkit source tree for this variant.

    ``s2opc`` extracts the checksum-pinned release tarball. ``s2opc-master``
    and ``s2opc-commit`` track their pinned ref (a fixed "master" for the
    former, --s2opc-commit for the latter) and check out whatever it
    resolves to; ``workers.git_commit`` then reads the result back locally,
    so the usual input-fingerprint staleness check (``preflight``) rebuilds
    whenever that ref has moved (or names a different commit) and skips the
    cmake build otherwise, in this process and later ones alike.

    ``s2opc-commit`` names an exact commit more often than a moving ref
    (e.g. reviewing the same merge-request commit across several build
    calls): if that commit is already an object in the local checkout (a
    prior ``--s2opc-commit`` build left it there), check it out directly
    instead of fetching gitlab.com/systerel/S2OPC again. ``s2opc-master``
    always names the "master" branch, which has to be re-fetched to see
    whether it has moved, so it skips this check.
    """
    git = workers.PINS[name].get("git")
    if git is None:
        return unpack(name, "s2opc")
    destination = workers.git_source_dir(name)
    env = os.environ.copy()
    if not (destination / ".git").is_dir():
        shutil.rmtree(destination, ignore_errors=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "init", str(destination)], cwd=ROOT, env=env, verbose=verbose)
        run(["git", "remote", "add", "origin", git["url"]], cwd=destination, env=env, verbose=verbose)
    else:
        # --s2opc-commit's URL can change between invocations; a checkout left
        # over from an earlier one would otherwise keep fetching from whatever
        # origin was set when the checkout was first created.
        run(["git", "remote", "set-url", "origin", git["url"]], cwd=destination, env=env, verbose=verbose)
    ref = git["ref"]
    have_locally = name == "s2opc-commit" and subprocess.run(
        ["git", "cat-file", "-e", f"{ref}^{{commit}}"],
        cwd=destination, env=env, capture_output=True,
    ).returncode == 0
    if have_locally:
        print(f"{ref} already present in {destination}, skipping fetch from {git['url']}")
        run(["git", "checkout", "--detach", ref], cwd=destination, env=env, verbose=verbose)
    else:
        print(f"Fetching {ref} from {git['url']}...")
        run(["git", "fetch", "--depth", "1", "origin", ref], cwd=destination, env=env, verbose=verbose)
        run(["git", "checkout", "--detach", "FETCH_HEAD"], cwd=destination, env=env, verbose=verbose)
    run(["git", "clean", "-fdx"], cwd=destination, env=env, verbose=verbose)
    return destination


def build_milo(verbose: bool) -> None:
    jdk = unpack("milo", "jdk")
    maven = unpack("milo", "maven")
    env = workers.environment("milo")
    env.update(JAVA_HOME=str(jdk), PATH=f"{jdk / 'bin'}{os.pathsep}{env.get('PATH', '')}")
    source = workers.SDKS["milo"].source
    run(
        [str(maven / "bin/mvn"), "-B", "-q", f"-Dmaven.repo.local={workers.STATE / 'm2'}", "clean", "package"],
        cwd=source,
        env=env,
        verbose=verbose,
    )
    output = workers.SDKS["milo"].output
    shutil.copy2(source / "target/server.jar", output / "server.jar")
    shutil.copytree(source / "target/lib", output / "lib")


def build_gopcua(verbose: bool) -> None:
    go = unpack("gopcua", "go")
    env = workers.environment("gopcua")
    env.update(
        GOROOT=str(go),
        GOTOOLCHAIN="local",
        GOPATH=str(workers.STATE / "go"),
        GOMODCACHE=str(workers.STATE / "go/mod"),
        GOCACHE=str(workers.STATE / "go/cache"),
        GOFLAGS="-mod=readonly",
        CGO_ENABLED="0",
    )
    source = workers.SDKS["gopcua"].source
    output = workers.SDKS["gopcua"].output
    run([str(go / "bin/go"), "build", "-trimpath", "-o", str(output / "server"), "."], cwd=source, env=env, verbose=verbose)


def rust_environment() -> dict[str, str]:
    """Keep compiler selection, flags and Cargo state local to this benchmark."""
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("CARGO_", "RUST")) and key not in {"LD_PRELOAD", "LD_LIBRARY_PATH"}
    }
    rust = ROOT / "deps/rust"
    env.update(
        PATH=f"{rust / 'bin'}{os.pathsep}{env.get('PATH', '')}",
        CARGO_HOME=str(workers.STATE / "cargo"),
        CARGO_TARGET_DIR=str(workers.STATE / "async-opcua-target"),
        RUSTC=str(rust / "bin/rustc"),
        RUSTDOC=str(rust / "bin/rustdoc"),
    )
    return env


def prepare_async_opcua(verbose: bool) -> dict[str, str]:
    """Install checksum-pinned Rust components and the SDK's session-only patch."""
    rust = ROOT / "deps/rust"
    for component in ("rustc", "rust-std", "cargo", "rustfmt-preview"):
        pin = workers.PINS["async-opcua"]["archives"][component]
        stamp = rust / f".{component}-sha256"
        if not stamp.is_file() or stamp.read_text().strip() != pin["sha256"]:
            bundle = unpack("async-opcua", component)
            run(
                ["sh", str(bundle / "install.sh"), f"--prefix={rust}", "--disable-ldconfig"],
                cwd=bundle, env=os.environ.copy(), verbose=verbose,
            )
            stamp.write_text(pin["sha256"] + "\n")
    source = unpack("async-opcua", "source")
    patch = workers.SDKS["async-opcua"].source / "session-nonce.patch"
    env = rust_environment()
    # --check rejects a changed upstream source; --reverse --check recognizes
    # an already applied patch without modifying it a second time.
    command = ["git", "apply", "--directory", str(source.relative_to(ROOT))]
    if subprocess.run(command + ["--check", str(patch)], cwd=ROOT, env=env, capture_output=True).returncode == 0:
        run(command + [str(patch)], cwd=ROOT, env=env, verbose=verbose)
    else:
        run(command + ["--reverse", "--check", str(patch)], cwd=ROOT, env=env, verbose=verbose)
    return env


def build_async_opcua(verbose: bool) -> None:
    env = prepare_async_opcua(verbose)
    sdk = workers.SDKS["async-opcua"]
    run(
        [str(ROOT / "deps/rust/bin/cargo"), "build", "--release", "--locked", "--jobs", "2"],
        cwd=sdk.source, env=env, verbose=verbose,
    )
    shutil.copy2(Path(env["CARGO_TARGET_DIR"]) / "release/benchmark-async-opcua", sdk.output / "server")


def cmake_install(source: Path, build: Path, options: list[str], verbose: bool, *, prefix: Path) -> None:
    env = os.environ.copy()
    run(
        ["cmake", "-S", str(source), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
         f"-DCMAKE_INSTALL_PREFIX={prefix}", f"-DCMAKE_PREFIX_PATH={prefix}", *options],
        cwd=ROOT, env=env, verbose=verbose,
    )
    run(["cmake", "--build", str(build), "-j", str(os.cpu_count() or 1), "--target", "install"], cwd=ROOT, env=env, verbose=verbose)


# S2OPC sizes its tables at compile time. These are the documented knobs
# (sopc_toolkit_config_constants.h, sopc_common_constants.h), raised to what
# the suites ask of every server: 32+ concurrent sessions, 10,000-node
# batches, and 4k-frame arrays in 64 KiB chunks. Everything else is stock.
S2OPC_LIMITS = {
    "SOPC_MAX_SESSIONS": 128,
    # Must exceed the session count (sopc_config_constants_check.h).
    "SOPC_MAX_SECURE_CONNECTIONS": 129,
    "SOPC_MAX_SOCKETS": 300,
    "SOPC_MAX_SOCKETS_CONNECTIONS": 150,
    "SOPC_MAX_OPERATIONS_PER_MSG": 100000,
    "SOPC_DEFAULT_RECEIVE_MAX_NB_CHUNKS": 1024,
    "SOPC_DEFAULT_SEND_MAX_NB_CHUNKS": 1024,
    "SOPC_DEFAULT_MAX_ARRAY_LENGTH": 1 << 24,
}


def build_s2opc(name: str, verbose: bool) -> None:
    prefix = s2opc_prefix(name)
    scratch = ROOT / f"deps/{name}-build"
    mbedtls = unpack(name, "mbedtls")
    expat = unpack(name, "expat")
    s2opc_src = s2opc_source(name, verbose)
    stamp = prefix / ".o6-inputs"
    pin = workers.PINS[name]
    if "git" in pin:
        pin = {**pin, "commit": workers.git_commit(name)}
    toolkit = json.dumps([pin, S2OPC_LIMITS], sort_keys=True)
    if not stamp.is_file() or stamp.read_text() != toolkit:
        shutil.rmtree(prefix, ignore_errors=True)
        shutil.rmtree(scratch, ignore_errors=True)
        common = ["-DCMAKE_POSITION_INDEPENDENT_CODE=ON", "-DBUILD_SHARED_LIBS=OFF"]
        cmake_install(mbedtls, scratch / "mbedtls",
                      common + ["-DENABLE_TESTING=OFF", "-DENABLE_PROGRAMS=OFF"], verbose, prefix=prefix)
        cmake_install(expat, scratch / "expat",
                      common + ["-DEXPAT_BUILD_TESTS=OFF", "-DEXPAT_BUILD_TOOLS=OFF", "-DEXPAT_BUILD_EXAMPLES=OFF",
                                "-DEXPAT_BUILD_DOCS=OFF", "-DEXPAT_SHARED_LIBS=OFF"], verbose, prefix=prefix)
        defines = " ".join(f"-D{key}={value}" for key, value in S2OPC_LIMITS.items())
        cmake_install(s2opc_src, scratch / "s2opc",
                      common + ["-DENABLE_TESTING=OFF", "-DENABLE_SAMPLES=OFF", "-DS2OPC_CLIENTSERVER_ONLY=ON",
                                "-DWARNINGS_AS_ERRORS=OFF", f"-DCMAKE_C_FLAGS={defines}"], verbose, prefix=prefix)
        stamp.write_text(toolkit)
    source = workers.SDKS[name].source
    output = workers.SDKS[name].output
    cmake = scratch / "server"
    shutil.rmtree(cmake, ignore_errors=True)
    run(["cmake", "-S", str(source), "-B", str(cmake), "-DCMAKE_BUILD_TYPE=Release",
         f"-DCMAKE_PREFIX_PATH={prefix}", f"-DO6_REPOSITORY_ROOT={ROOT}",
         f"-DCMAKE_C_FLAGS={' '.join(f'-D{k}={v}' for k, v in S2OPC_LIMITS.items())}"],
        cwd=ROOT, env=os.environ.copy(), verbose=verbose)
    run(["cmake", "--build", str(cmake), "-j", str(os.cpu_count() or 1)], cwd=ROOT, env=os.environ.copy(), verbose=verbose)
    shutil.copy2(cmake / "server", output / "server")
    shutil.copy2(cmake / "counter", output / "counter")
    nodeset = s2opc_src / "samples/ClientServer/data/address_space/s2opc_base_nodeset_origin.xml"
    shutil.copy2(nodeset, output / "base_nodeset.xml")
    shutil.rmtree(cmake, ignore_errors=True)


def build_node_opcua_fronts(verbose: bool) -> None:
    """Nothing to compile: check that the stock install (--node) serves front threads, and record its version."""
    from common import node_workers

    node_workers.preflight({"server"}, "throughput")
    probe = "import('node-opcua').then(m => { if (!m.FrontThreadEngine) process.exit(3); })"
    run([str(node_workers.NODE), "-e", probe], cwd=node_workers.SOURCE, env=node_workers.environment(), verbose=verbose)
    package = json.loads((node_workers.SOURCE / "toolchain.json").read_text())["package"]
    (workers.SDKS["node-opcua-fronts"].output / "node-opcua.json").write_text(json.dumps({"node-opcua": package}) + "\n")


BUILDERS = {
    "milo": build_milo,
    "s2opc": lambda verbose: build_s2opc("s2opc", verbose),
    "s2opc-master": lambda verbose: build_s2opc("s2opc-master", verbose),
    "s2opc-commit": lambda verbose: build_s2opc("s2opc-commit", verbose),
    "gopcua": build_gopcua,
    "async-opcua": build_async_opcua,
    "node-opcua-fronts": build_node_opcua_fronts,
}


def build_one(name: str, *, verbose: bool, force: bool) -> bool:
    sdk = workers.SDKS[name]
    marker = sdk.output / "provenance.json"
    try:
        if platform.system() != "Linux" or platform.machine() != "x86_64":
            raise RuntimeError("the pinned SDK toolchains are for Linux x86_64")
        if "git" in workers.PINS[name]:
            # Resolve today's tracked-ref commit before the staleness check below,
            # so a moved ref is rebuilt even without --rebuild.
            s2opc_source(name, verbose)
            commit = workers.git_commit(name)
            if commit:
                print(f"{sdk.label}: tracking {workers.PINS[name]['git']['ref']} at {commit}")
        if not force:
            try:
                workers.preflight(name, "build")
                print(f"{sdk.label}: up to date.")
                return True
            except RuntimeError:
                pass
        print(f"Building {sdk.label}...")
        inputs = workers.input_fingerprint(name)
        shutil.rmtree(sdk.output, ignore_errors=True)
        sdk.output.mkdir(parents=True)
        BUILDERS[name](verbose)
        if inputs != workers.input_fingerprint(name):
            raise RuntimeError("sources changed during the build")
        manifest = {
            "inputs": inputs,
            "sdk": workers.PINS[name]["sdk"],
            "runtime": workers.PINS[name]["runtime"],
            "runtime_info": workers.runtime_info(name),
            "artifacts": workers.artifacts(name),
        }
        if name in ("s2opc", "s2opc-master", "s2opc-commit"):
            manifest["compile_limits"] = S2OPC_LIMITS
        if "git" in workers.PINS[name]:
            manifest["source_commit"] = workers.git_commit(name)
            manifest["source_ref"] = workers.PINS[name]["git"]["ref"]
        if name == "async-opcua":
            manifest["source_commit"] = workers.PINS[name]["commit"]
            manifest["cargo_lock_sha256"] = workers.file_hash(sdk.source / "Cargo.lock")
            manifest["patches"] = {"session-nonce.patch": workers.file_hash(sdk.source / "session-nonce.patch")}
        temporary = marker.with_suffix(".tmp")
        temporary.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
        temporary.replace(marker)
        print(f"Built {sdk.label}.")
        return True
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        marker.unlink(missing_ok=True)
        print(f"{sdk.label} setup failed: {error}")
        return False


def build(names: list[str], *, verbose: bool, force: bool) -> list[bool]:
    return [build_one(name, verbose=verbose, force=force) for name in names]
