"""The store behind files and images Claude shows, and markdown embeds."""

import base64
import os
import time

import pytest

import media

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "MEDIA_DIR", tmp_path / "media")


def test_a_file_outlives_its_original(tmp_path):
    src = tmp_path / "shot.png"
    src.write_bytes(PNG)
    item = media.add_file(str(src))
    src.unlink()
    assert (item["name"], item["kind"], item["mime"]) == ("shot.png", "image", "image/png")
    assert media.resolve(item["url"].removeprefix(media.URL_PREFIX)).read_bytes() == PNG


@pytest.mark.parametrize("name,data,kind", [
    ("a.md", b"# hi", "markdown"), ("a.py", b"x = 1", "text"), ("a.ts", b"let x", "text"),
    ("Makefile", b"all:\n", "text"), ("a.html", b"<p>", "html"), ("a.mp4", b"\0", "video"),
    ("a.pdf", b"%PDF", "pdf"), ("a.zip", b"PK\0\0", "file"), ("a.txt", ("é" * 4000).encode(), "text"),
])
def test_kinds(tmp_path, name, data, kind):
    (tmp_path / name).write_bytes(data)
    assert media.add_file(str(tmp_path / name))["kind"] == kind


@pytest.mark.parametrize("name", ["../devices.json", "..%2fdevices.json", "daemon.secret", "", "a" * 32 + "/../x", "a" * 32 + ".png\n"])
def test_names_cannot_leave_the_store(name):
    assert media.resolve(name) is None


def test_missing_file_and_directory(tmp_path):
    assert media.add_file(str(tmp_path / "nope.png")) is None
    assert media.add_file(str(tmp_path)) is None


def test_inline_image():
    item = media.add_base64(base64.b64encode(PNG).decode(), "image/png")
    assert item["kind"] == "image" and item["url"].endswith(".png")
    assert media.add_base64("not base64!", "image/png") is None


def test_embeds_point_at_stored_copies(tmp_path):
    (tmp_path / "a.png").write_bytes(PNG)
    (tmp_path / "with space.png").write_bytes(PNG)
    (tmp_path / "notes.md").write_text("# n")
    out = media.embed_local_files(
        f"See ![one]({tmp_path}/a.png), ![rel](a.png), ![sp](<{tmp_path}/with space.png>), "
        f"![f](file://{tmp_path}/with%20space.png) and ![doc](notes.md)", str(tmp_path))
    assert out.count(media.URL_PREFIX) == 5 and str(tmp_path) not in out
    assert out.count("#image)") == 4 and out.count("#markdown)") == 1


@pytest.mark.parametrize("text", [
    "![x](https://e.com/a.png)", "![x](data:image/png;base64,AA)", "![x](/nope/missing.png)", "[link](a.png)",
    "`![x](a.png)`", "```md\n![x](a.png)\n```", "~~~\n![x](a.png)", "plain",
])
def test_everything_else_is_untouched(tmp_path, text):
    (tmp_path / "a.png").write_bytes(PNG)
    assert media.embed_local_files(text, str(tmp_path)) == text


def test_prune_drops_old_copies(tmp_path):
    (tmp_path / "old.txt").write_text("old")
    (tmp_path / "new.txt").write_text("new")
    old = media.add_file(str(tmp_path / "old.txt"))
    name = old["url"].removeprefix(media.URL_PREFIX)
    past = time.time() - media.MAX_AGE_S - 10
    os.utime(media.MEDIA_DIR / name, (past, past))
    new = media.add_file(str(tmp_path / "new.txt"))
    assert media.resolve(name) is None
    assert media.resolve(new["url"].removeprefix(media.URL_PREFIX))
