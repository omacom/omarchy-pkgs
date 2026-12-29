#!/usr/bin/env python3
"""Group coupled rebuild_on PR builds and stage per-package outputs."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import heapq
import tarfile
from collections import defaultdict, deque
from pathlib import Path

MAX_GROUP_SLOTS = 8
DEFAULT_RUNNERS = {'["ubuntu-24.04-arm"]', '["ubuntu-latest"]', '["self-hosted","omarchy-builder"]'}


def _load_rebuild_edges(pkgbuilds: Path) -> dict[str, list[str]]:
    edges: dict[str, list[str]] = {}
    for meta_path in sorted(pkgbuilds.glob("*/.omarchy/package.json")):
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(f"pr-build-groups: unreadable {meta_path}: {exc}") from exc
        if isinstance(data, dict):
            triggers = [t for t in (data.get("rebuild_on") or []) if isinstance(t, str) and t]
            if triggers:
                edges[meta_path.parent.parent.name] = triggers
    return edges


def _topo_sort_group(comp: list[str], rebuild_edges: dict[str, list[str]]) -> list[str]:
    members = set(comp)
    indeg: dict[str, int] = {p: 0 for p in members}
    dependents: dict[str, list[str]] = {p: [] for p in members}
    for pkg in sorted(members):
        for trig in sorted(set(rebuild_edges.get(pkg, ()))):
            if trig in members and trig != pkg:
                dependents[trig].append(pkg)
                indeg[pkg] += 1
    ready = [p for p, d in indeg.items() if d == 0]
    heapq.heapify(ready)
    ordered: list[str] = []
    while ready:
        cur = heapq.heappop(ready)
        ordered.append(cur)
        for nxt in dependents[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                heapq.heappush(ready, nxt)
    if len(ordered) < len(members):
        raise SystemExit(f"pr-build-groups: rebuild_on cycle in {sorted(members - set(ordered))}")
    return ordered


def _choose_runner(entries: list[dict]) -> str:
    runners = sorted({e.get("runner", "") for e in entries})
    dedicated = [r for r in runners if r not in DEFAULT_RUNNERS]
    return dedicated[0] if dedicated else runners[0]


def cmd_plan(args: argparse.Namespace) -> int:
    entries: list[dict] = list(json.loads(args.matrix_json).get("include") or [])
    reused_map: dict[str, str] = json.loads(args.reused_json)
    targets = json.loads(args.signing_targets_json or os.environ.get("OMARCHY_SIGNING_TARGETS_JSON") or "{}")
    module_keys = {(m["package"], m["arch"]) for m in (targets.get("modules") or []) if isinstance(m, dict) and m.get("package") and m.get("arch")}
    rebuild_edges = _load_rebuild_edges(Path(args.pkgbuilds))

    by_arch: dict[str, dict[str, dict]] = defaultdict(dict)
    for entry in entries:
        by_arch[entry["arch"]][entry["package"]] = entry

    build_entries: list[dict] = []
    sim_entries: list[dict] = []
    reused_keys: list[str] = []

    for arch, pkg_map in by_arch.items():
        adj: dict[str, set[str]] = {p: set() for p in pkg_map}
        for pkg, triggers in rebuild_edges.items():
            if pkg not in pkg_map or (pkg, arch) in module_keys:
                continue
            for trig in triggers:
                if trig not in pkg_map or trig == pkg or (trig, arch) in module_keys:
                    continue
                for field in ("builder_arch", "channels"):
                    if pkg_map[pkg].get(field) != pkg_map[trig].get(field):
                        raise SystemExit(f"pr-build-groups: {pkg} and {trig} on {arch} disagree on {field}")
                adj[pkg].add(trig)
                adj[trig].add(pkg)

        visited: set[str] = set()
        for start in pkg_map:
            if start in visited:
                continue
            comp: list[str] = []
            q = deque([start])
            visited.add(start)
            while q:
                cur = q.popleft()
                comp.append(cur)
                for nxt in sorted(adj[cur]):
                    if nxt not in visited:
                        visited.add(nxt)
                        q.append(nxt)
            if len(comp) > MAX_GROUP_SLOTS:
                raise SystemExit(f"pr-build-groups: group on {arch} has {len(comp)} packages (max {MAX_GROUP_SLOTS}): {sorted(comp)}")
            if len(comp) > 1:
                comp = _topo_sort_group(comp, rebuild_edges)

            all_reused = all(bool(reused_map.get(f"{p}:{arch}")) for p in comp)
            for p in comp:
                sim = dict(pkg_map[p])
                if all_reused:
                    sim["download_url"] = reused_map[f"{p}:{arch}"]
                sim_entries.append(sim)
            if all_reused:
                reused_keys.extend(f"{p}:{arch}" for p in comp)
                continue
            if len(comp) == 1:
                build_entries.append({**pkg_map[comp[0]], "packages": comp[0]})
            else:
                pub_arches = " ".join(dict.fromkeys(t for p in comp for t in str(pkg_map[p].get("publish_arches", arch)).split()))
                build_entries.append({
                    "package": "+".join(comp),
                    "packages": " ".join(comp),
                    "arch": arch,
                    "channels": pkg_map[comp[0]].get("channels", "edge"),
                    "publish_arches": pub_arches,
                    "runner": _choose_runner([pkg_map[p] for p in comp]),
                    "builder_arch": pkg_map[comp[0]].get("builder_arch", arch),
                })

    print(json.dumps({"build_matrix": {"include": build_entries}, "sim_matrix": {"include": sim_entries}, "reused": reused_keys}))
    return 0


def cmd_stage(args: argparse.Namespace) -> int:
    packages = args.packages.split()
    if not packages or len(packages) > MAX_GROUP_SLOTS:
        raise SystemExit(f"pr-build-groups: expected 1..{MAX_GROUP_SLOTS} packages, got {len(packages)}")

    out_dir, by_pkg = Path(args.output_dir), Path(args.result_dir) / "by-package"
    if not by_pkg.is_dir():
        raise SystemExit(f"pr-build-groups: missing bin/build manifest directory {by_pkg}")

    staged: list[tuple[str, list[Path]]] = []
    seen_files: set[str] = set()
    for pkg in packages:
        manifest = by_pkg / pkg
        if not manifest.is_file():
            continue  # skipped as already on edge during a grouped run
        names = [l.strip() for l in manifest.read_text(encoding="utf-8").splitlines() if l.strip()]
        if not names:
            raise SystemExit(f"pr-build-groups: empty artifact manifest for {pkg}: {manifest}")
        files: list[Path] = []
        for name in names:
            if "/" in name or name in (".", "..") or name in seen_files:
                raise SystemExit(f"pr-build-groups: invalid or duplicate artifact {name!r} in {manifest}")
            path = out_dir / name
            if not path.is_file():
                raise SystemExit(f"pr-build-groups: manifest {manifest} names missing file {path}")
            seen_files.add(name)
            files.append(path)
        staged.append((pkg, files))

    extra = sorted(p.name for p in by_pkg.iterdir() if p.is_file() and p.name not in set(packages))
    if extra:
        raise SystemExit(f"pr-build-groups: unexpected built packages in {by_pkg}: {extra}")
    if not staged:
        raise SystemExit(f"pr-build-groups: no built packages found under {by_pkg} for {packages}")

    stage_root = Path(args.stage_dir)
    if stage_root.exists():
        shutil.rmtree(stage_root)
    stage_root.mkdir(parents=True)

    outputs = [("count", str(len(staged)))]
    for idx, (pkg, files) in enumerate(staged, start=1):
        proc = subprocess.run(
            ["git", "-c", "safe.directory=*", "-C", args.repo, "rev-parse", f"{args.tree_sha}:pkgbuilds/{pkg}"],
            capture_output=True, text=True, check=False,
        )
        tree = proc.stdout.strip()
        if proc.returncode != 0 or not tree:
            raise SystemExit(f"pr-build-groups: failed git tree hash for {args.tree_sha}:pkgbuilds/{pkg}: {proc.stderr.strip()}")
        files_dir = stage_root / f"p{idx}" / "files"
        files_dir.mkdir(parents=True)
        tar_path = stage_root / f"p{idx}" / "packages.tar"
        with tarfile.open(tar_path, "w") as tf:
            for src in files:
                shutil.copy2(src, files_dir / src.name)
                tf.add(src, arcname=src.name)
        outputs.extend([
            (f"p{idx}_dir", pkg), (f"p{idx}_tree", tree), (f"p{idx}_path", str(files_dir)),
            (f"p{idx}_label", f"{pkg}-{args.arch}-{tree}"), (f"p{idx}_tar", str(tar_path)),
        ])

    lines = "".join(f"{k}={v}\n" for k, v in outputs)
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(lines)
    else:
        sys.stdout.write(lines)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan and stage grouped rebuild_on PR builds.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--pkgbuilds", required=True)
    p_plan.add_argument("--matrix-json", required=True)
    p_plan.add_argument("--reused-json", default="{}")
    p_plan.add_argument("--signing-targets-json", default="")
    p_plan.set_defaults(func=cmd_plan)

    p_stage = sub.add_parser("stage")
    for flag, kw in [
        ("--repo", {"default": "."}), ("--arch", {"required": True}), ("--tree-sha", {"default": "HEAD"}),
        ("--packages", {"required": True}), ("--output-dir", {"required": True}), ("--result-dir", {"required": True}),
        ("--stage-dir", {"required": True}), ("--github-output", {"default": os.environ.get("GITHUB_OUTPUT", "")}),
    ]:
        p_stage.add_argument(flag, **kw)
    p_stage.set_defaults(func=cmd_stage)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
