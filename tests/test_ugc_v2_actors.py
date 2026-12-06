"""Actor discovery, upload validation and private desktop resource isolation."""

import json
from io import BytesIO

import pytest
from PIL import Image

from app import paths
from app.services.ugc import hook_provider
from app.services.ugc.actors import (
    list_actors,
    resolve_actor,
    resolve_task_portrait,
    save_custom_actor,
    save_task_portrait,
)
from app.services.ugc.media import ffmpeg


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder = tmp_path / "home"
    monkeypatch.setenv("MPT_HOME", str(folder))
    return folder


@pytest.fixture
def png():
    stream = BytesIO()
    Image.new("RGB", (24, 36), "orange").save(stream, "PNG")
    return stream.getvalue()


def test_discovery_and_rotation(home, png, tmp_path):
    assert resolve_actor(None, 1) is None
    a = save_custom_actor(
        "Alex",
        "My photo.PNG",
        png,
        actor_id="a",
        default_voice="en-US-AriaNeural",
    )
    video = tmp_path / "test.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=green:s=90x160:r=24:d=1", video)
    b = save_custom_actor("Blake", "talk.mp4", video.read_bytes(), actor_id="b")
    root = paths.resource_directory("ugc_actors")
    assert a.portrait_image == root / "a" / "portrait.png"
    assert a.profile.default_voice == "en-US-AriaNeural"
    assert b.reference_video == root / "b" / "reaction.mp4"
    assert list_actors() == [a, b]
    assert [resolve_actor(None, i) for i in (1, 2, 3)] == [a, b, a]
    assert resolve_actor("a", 2) == a
    with pytest.raises(ValueError, match="exists"):
        save_custom_actor("Overwrite", "new.png", png, actor_id="a")
    assert resolve_actor("a", 1) == a


def test_reject_bad_ids_names_and_fake_media(home, png):
    for bad in ("../actor", "a/b", "D:\\actor", "NUL", ".hidden", " leading", ""):
        with pytest.raises(ValueError):
            save_custom_actor("name", "photo.png", png, actor_id=bad)
        with pytest.raises(ValueError):
            resolve_actor(bad, 1)
    for name, data in (
        ("../image.png", png),
        ("..\\image.png", png),
        ("https://example.org/a.png", png),
        ("CON.png", png),
        ("photo:other.png", png),
        ("not-jpeg.jpg", png),
        ("bad.mp4", b"ffconcat version 1.0"),
        ("empty.png", b""),
    ):
        with pytest.raises(ValueError):
            save_custom_actor("name", name, data, actor_id="alex")
        assert not (home / "resource" / "ugc_actors" / "alex").exists()


def test_untrusted_profiles_are_ignored(home, png):
    good = save_custom_actor("Alex", "face.png", png, actor_id="valid")
    root = paths.resource_directory("ugc_actors")
    for folder, actor_id, image in (
        ("nested", "nested", "../valid/portrait.png"),
        ("remote", "remote", "https://example.org/face.png"),
        ("duplicate", "valid", "portrait.png"),
        ("symlink", "symlink", "face.png"),
        (".hidden", "hidden", "face.png"),
    ):
        entry = root / folder
        entry.mkdir()
        profile = dict(actor_id=actor_id, display_name="bad", portrait_image=image)
        (entry / "actor.json").write_text(json.dumps(profile))
    (root / "symlink/face.png").symlink_to(good.portrait_image)
    (root / "linked").symlink_to(root / "valid", target_is_directory=True)
    (root / "json_link").mkdir()
    (root / "json_link/actor.json").symlink_to(root / "valid/actor.json")
    assert list_actors() == [good]
    for actor_id in ("nested", "remote", "duplicate", "symlink", "linked", "json_link"):
        with pytest.raises(ValueError):
            resolve_actor(actor_id, 1)


def test_portrait_cannot_escape_current_task(home, png):
    tmp = home / "storage" / "ugc_tasks" / "a" / "tmp"
    tmp.mkdir(parents=True)
    path = save_task_portrait(tmp, "uploaded.png", png)
    assert resolve_task_portrait(str(path), tmp) == path
    assert resolve_task_portrait(path.name, tmp) == path
    outside = tmp.parent / "outside.png"
    outside.write_bytes(png)
    (tmp / "link.png").symlink_to(outside)
    for name in (
        str(outside),
        "../outside.png",
        str(tmp / ".." / "outside.png"),
        "link.png",
    ):
        with pytest.raises(ValueError):
            resolve_task_portrait(name, tmp)
    with pytest.raises(ValueError):
        save_task_portrait(tmp, "../outside.png", png)
    with pytest.raises(ValueError):
        save_task_portrait(tmp, "clip.mp4", png)
    assert not list_actors()


def test_switching_home_seeds_guides_but_never_private_media(
    home, tmp_path, monkeypatch
):
    source = tmp_path / "source"
    monkeypatch.setattr(paths, "SOURCE_ROOT", source)
    monkeypatch.setattr(paths, "is_source_checkout", lambda: True)
    for name in ("ugc_actors", "ugc_hooks"):
        resource = source / "resource" / name
        resource.mkdir(parents=True)
        (resource / "README.txt").write_text("guide")
        (resource / "secret.mp4").write_bytes(b"private")
    paths.resource_directory()
    for name in ("ugc_actors", "ugc_hooks"):
        target = paths.resource_directory(name)
        assert target == home / "resource" / name
        assert list(target.iterdir()) == [target / "README.txt"]


@pytest.mark.parametrize(
    "link", ["resource", "resource/ugc_actors", "resource/ugc_hooks"]
)
def test_resource_symlink_does_not_redirect_seeding_or_upload(
    home, tmp_path, link, png
):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = home / link
    target.parent.mkdir(parents=True)
    target.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        if link.endswith("ugc_hooks"):
            paths.resource_directory("ugc_hooks")
        else:
            save_custom_actor("Alex", "photo.png", png)
    assert not list(outside.iterdir())


@pytest.mark.parametrize(
    "size, expected",
    [((4000, 32), (24, 32)), ((32, 4000), (32, 64)), ((90, 160), (90, 160))],
)
def test_motion_bounds_the_canvas_before_upscaling(
    monkeypatch, tmp_path, size, expected
):
    source, cropped = tmp_path / "portrait.png", tmp_path / "crop.png"
    Image.new("RGB", size, "coral").save(source)

    def inspect(*args):
        # Run only the filters preceding scale, so a regression cannot
        # allocate the very large intermediate this test guards against.
        filters = args[args.index("-vf") + 1]
        pre, separator, _ = filters.partition(",scale=")
        assert separator and pre.startswith("crop=")
        ffmpeg("-i", source, "-vf", pre, "-frames:v", "1", cropped)

    monkeypatch.setattr(hook_provider, "ffmpeg", inspect)
    hook_provider._animate(source, "zoom_in", 5, tmp_path / "hook.mp4")
    with Image.open(cropped) as image:
        assert image.size == expected
