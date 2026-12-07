"""Migrate validated originals to OSS and verify them by SHA-256, without deleting sources."""

import argparse
import hashlib
import json
import tempfile
from collections import Counter
from pathlib import Path

from app import paths
from app.services.ugc import actors, hook_library, library_assets, library_templates


def _files(resource: Path):
    root = resource / "ugc_actors"
    if root.exists():
        if root.resolve() != root:
            raise ValueError("Unsafe actor library.")
        for folder in sorted(root.iterdir()):
            if folder.name.startswith(".") or not folder.is_dir():
                continue
            actor = actors._load(folder)
            prefix = f"library/actors/{actor.profile.actor_id}/"
            for media in [actor.portrait_image, actor.reference_video]:
                if media:
                    yield prefix + media.name, media
            yield prefix + "actor.json", folder / "actor.json"

    hooks = resource / "ugc_hooks"
    for directory in [hooks, *(hooks / tag for tag in hook_library.EMOTION_TAGS)]:
        if directory.resolve() != directory:
            raise ValueError("Unsafe hook library.")
        for clip in hook_library._scan_video_dir(directory):
            hook_library._validate_video_file(clip)
            yield "library/hooks/" + clip.relative_to(hooks).as_posix(), clip

    templates = resource / "ugc_templates"
    if templates.resolve() != templates:
        raise ValueError("Unsafe template library.")
    for item in sorted(templates.glob("*.json")):
        if (
            item.is_symlink()
            or not item.is_file()
            or item.stat().st_size > library_templates.MAX_TEMPLATE_BYTES
        ):
            raise ValueError("Invalid template file.")
        name = library_templates.template_name(item.name)
        library_templates.validate_template(item.read_bytes())
        yield "library/templates/" + name, item


def migrate_library(resource: Path, store, *, verify_only: bool = False) -> dict:
    resource = Path(resource).absolute()
    if not resource.is_dir() or resource.resolve() != resource:
        raise ValueError("Set --resource-dir to the real, existing resource directory.")
    counts = Counter()
    uploaded = checked = total = 0
    digest = hashlib.sha256()
    with (
        library_assets.edit_lock(),
        tempfile.TemporaryDirectory(prefix="ugc-library-verify-") as tmp,
    ):
        for key, source in _files(resource):
            local_sha = library_assets.sha256_file(source)
            size = source.stat().st_size
            if verify_only:
                stamp = store.stat(key)
                if stamp.size != size or stamp.sha256 != local_sha:
                    raise ValueError(f"Remote metadata differs for {key}.")
                target = Path(tmp) / "object"
                store.download_file(key, target)
                if (
                    target.stat().st_size != size
                    or library_assets.sha256_file(target) != local_sha
                ):
                    raise ValueError(f"Remote verification failed for {key}.")
                target.unlink()
                checked += 1
            elif library_assets.put_new_or_same(store, key, source):
                uploaded += 1
            else:
                checked += 1
            digest.update(f"{key}\t{size}\t{local_sha}\n".encode("utf-8"))
            counts[key.split("/")[1]] += 1
            total += size
    return {
        "verify_only": verify_only,
        "objects": sum(counts.values()),
        "uploaded": uploaded,
        "verified": checked,
        "bytes": total,
        "by_library": dict(counts),
        "manifest_sha256": digest.hexdigest(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--resource-dir", type=Path, default=paths.runtime_root() / "resource"
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Download and hash each original object again.",
    )
    args = parser.parse_args()
    store = library_assets.get_store()
    if store is None:
        parser.exit(2, "An enabled OSS library configuration is required.\n")
    try:
        report = migrate_library(args.resource_dir, store, verify_only=args.verify_only)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"Migration stopped: {exc}\n")
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
