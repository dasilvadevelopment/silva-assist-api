"""Unit tests for storage helpers (slugify, paths, atomic moves)."""

from datetime import date
from decimal import Decimal
from pathlib import Path

from app.services import storage


class TestSlugify:
    def test_plain(self) -> None:
        assert storage.slugify("De Gouden Leeuw") == "de-gouden-leeuw"

    def test_dutch_accents(self) -> None:
        assert storage.slugify("Café Zürich") == "cafe-zurich"
        assert storage.slugify("Héérlijk") == "heerlijk"

    def test_special_chars(self) -> None:
        assert storage.slugify("A.B.C & Co!!") == "a-b-c-co"

    def test_empty(self) -> None:
        assert storage.slugify("") == ""
        assert storage.slugify(None) == ""
        assert storage.slugify("!!!") == ""


class TestBuildFileStem:
    def test_full(self) -> None:
        stem = storage.build_file_stem(date(2026, 12, 5), "De Gouden Leeuw", Decimal("47.5"))
        assert stem == "2026-12-05_de-gouden-leeuw_47.50"

    def test_no_merchant(self) -> None:
        stem = storage.build_file_stem(date(2026, 1, 2), None, Decimal("10"))
        assert stem == "2026-01-02_unknown_10.00"

    def test_no_amount(self) -> None:
        stem = storage.build_file_stem(date(2026, 1, 2), "AH", None)
        assert stem == "2026-01-02_ah"

    def test_no_date(self) -> None:
        stem = storage.build_file_stem(None, "AH", Decimal("3"))
        assert stem == "unknown-date_ah_3.00"


class TestBuildTargetDir:
    def test_city(self) -> None:
        path = storage.build_target_dir(Path("/data/files"), "bills", "Amsterdam", True)
        assert path == Path("/data/files/bills/amsterdam")

    def test_unknown_city(self) -> None:
        path = storage.build_target_dir(Path("/data/files"), "receipts", None, True)
        assert path == Path("/data/files/receipts/unknown-location")


class TestUniquePath:
    def test_no_collision(self, tmp_path: Path) -> None:
        assert storage.unique_path(tmp_path, "stem", ".jpg") == tmp_path / "stem.jpg"

    def test_collision_appends_counter(self, tmp_path: Path) -> None:
        (tmp_path / "stem.jpg").write_bytes(b"x")
        (tmp_path / "stem-2.jpg").write_bytes(b"x")
        assert storage.unique_path(tmp_path, "stem", ".jpg") == tmp_path / "stem-3.jpg"


class TestAtomicMove:
    def test_moves_and_creates_parents(self, tmp_path: Path) -> None:
        source = tmp_path / "src" / "file.jpg"
        source.parent.mkdir()
        source.write_bytes(b"data")
        target = tmp_path / "dst" / "nested" / "file.jpg"

        result = storage.atomic_move(source, target)

        assert result == target
        assert target.read_bytes() == b"data"
        assert not source.exists()

class TestFallbackStem:
    def test_original_filename_when_no_date_and_no_merchant(self) -> None:
        stem = storage.build_file_stem(None, None, None, fallback="DnD Character Sheet")
        assert stem == "dnd-character-sheet"

    def test_fallback_ignored_when_there_is_a_date_or_merchant(self) -> None:
        assert storage.build_file_stem(None, "AH", None, fallback="x") == "unknown-date_ah"

    def test_no_usable_fallback_keeps_the_placeholders(self) -> None:
        assert storage.build_file_stem(None, None, None, fallback="!!!") == "unknown-date_unknown"
