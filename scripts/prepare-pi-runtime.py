"""Prepare the bundled Pi agent runtime (worker + npm packages + portable Node.js)."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIN_NODE = (22, 19, 0)


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def parse_version(text: str) -> tuple[int, int, int]:
    m = re.search(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    if not m:
        raise RuntimeError(f"Cannot parse Node version: {text!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def probe_node(node_path: Path) -> str:
    res = subprocess.run(
        [str(node_path), "-v"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    if res.returncode != 0:
        raise RuntimeError(f"Node executable failed ({node_path}): {res.stderr.strip()}")
    ver_str = res.stdout.strip()
    ver = parse_version(ver_str)
    if ver < MIN_NODE:
        raise RuntimeError(
            f"Node {ver_str} at {node_path} is older than required >= {'.'.join(map(str, MIN_NODE))}"
        )
    return ver_str


def find_node(explicit: Path | None, bundled_target: Path) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(explicit)
    env_node = os.environ.get("STUDY_NODE_BIN")
    if env_node:
        candidates.append(Path(env_node))
    if bundled_target.is_file():
        candidates.append(bundled_target)
    which = shutil.which("node")
    if which:
        candidates.append(Path(which))
    for path in candidates:
        if path.is_file():
            return path.resolve()
    raise RuntimeError("No compatible Node.js executable found (>= 22.19.0 required).")


def prepare(pi_dir: Path, explicit_node: Path | None = None) -> None:
    worker = pi_dir / "worker.mjs"
    pkg_json = pi_dir / "package.json"
    pkg_lock = pi_dir / "package-lock.json"
    if not worker.is_file() or not pkg_json.is_file():
        raise RuntimeError(f"Missing Pi worker files in {pi_dir}")

    pi_core_pkg = pi_dir / "node_modules/@earendil-works/pi-agent-core/package.json"
    pi_ai_pkg = pi_dir / "node_modules/@earendil-works/pi-ai/package.json"
    if not pi_core_pkg.is_file() or not pi_ai_pkg.is_file():
        npm_cmd = shutil.which("npm.cmd") or shutil.which("npm")
        if not npm_cmd:
            raise RuntimeError("npm not found and runtime/pi/node_modules is missing")
        subprocess.run(
            [npm_cmd, "ci", "--omit=dev", "--no-audit", "--no-fund"],
            cwd=pi_dir,
            check=True,
        )
    if not pi_core_pkg.is_file() or not pi_ai_pkg.is_file():
        raise RuntimeError("Pi dependencies missing after npm ci")

    core_ver = json.loads(pi_core_pkg.read_text(encoding="utf-8")).get("version", "unknown")
    ai_ver = json.loads(pi_ai_pkg.read_text(encoding="utf-8")).get("version", "unknown")

    node_dir = pi_dir / "node"
    node_dir.mkdir(parents=True, exist_ok=True)
    bundled_node = node_dir / ("node.exe" if os.name == "nt" else "node")
    source_node = find_node(explicit_node, bundled_node)
    node_version = probe_node(source_node)

    if source_node.resolve() != bundled_node.resolve():
        tmp = bundled_node.with_suffix(bundled_node.suffix + ".next")
        shutil.copy2(source_node, tmp)
        os.replace(tmp, bundled_node)
        probe_node(bundled_node)

    node_license = source_node.parent / "LICENSE"
    if node_license.is_file():
        shutil.copy2(node_license, node_dir / "LICENSE")

    # Smoke-verify bundled node can parse worker.mjs without PATH
    clean_env = {k: v for k, v in os.environ.items() if k.upper() != "PATH"}
    check = subprocess.run(
        [str(bundled_node), "--check", str(worker)],
        cwd=pi_dir,
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    if check.returncode != 0:
        raise RuntimeError(f"worker.mjs syntax check failed: {check.stderr.strip()}")

    tracked = [
        "worker.mjs",
        "package.json",
        "package-lock.json",
        bundled_node.relative_to(pi_dir).as_posix(),
    ]
    manifest = {
        "node_version": node_version,
        "pi_agent_core": core_ver,
        "pi_ai": ai_ver,
        "files": {rel: digest(pi_dir / rel) for rel in tracked if (pi_dir / rel).is_file()},
    }
    manifest_tmp = pi_dir / "pi-manifest.json.next"
    manifest_tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    os.replace(manifest_tmp, pi_dir / "pi-manifest.json")
    print(
        json.dumps(
            {
                "ok": True,
                "pi_dir": str(pi_dir),
                "node_version": node_version,
                "bundled_node": str(bundled_node),
                "pi_agent_core": core_ver,
                "pi_ai": ai_ver,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--pi-dir", type=Path, default=ROOT / "runtime/pi")
    parser.add_argument("--node", type=Path)
    args = parser.parse_args()
    prepare(args.pi_dir.resolve(), args.node)
