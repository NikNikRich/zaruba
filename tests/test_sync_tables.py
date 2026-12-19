"""Таблицы предпросмотра: данные, overlay и страницы в режиме `preview`."""

from __future__ import annotations

import csv
import io
import json
import re
import shutil
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from pydantic import ValidationError

from zaruba import sync_tables as sync_tables_module
from zaruba.config import Settings
from zaruba.content import (
    ContentError,
    load_edition,
    load_scores,
    load_site,
    merge_overlay,
    overlay_dir,
)
from zaruba.main import create_app
from zaruba.models import AlertStatus, Edition, JudgeScore, ScoreFeed
from zaruba.sync_tables import (
    ALERT_COLUMNS,
    COLUMN_HINTS,
    COLUMN_TITLES,
    DEFAULT_SHEETS_TIMEOUT,
    SCORE_COLUMNS,
    SCORES_FILENAME,
    SHEETS_ID_ENV,
    SHEETS_MAP_ENV,
    TABLE_SPECS,
    TAG_PREVIEW,
    TAG_REAL,
    TableError,
    TableSpec,
    _base_rows,
    _check_scores,
    build_overlay,
    drop_preview,
    fetch_sheet_text,
    fetch_sheets,
    main,
    parse_alerts,
    parse_scores,
    read_scores,
    read_table,
    sheet_export_url,
    sheet_sources,
    timing_patches,
    write_overlay,
    write_scores,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TABLES = REPO_ROOT / "docs" / "templates"
BASE = REPO_ROOT / "content" / "editions" / "2026.yaml"


def _tables_copy(tmp_path: Path) -> Path:
    target = tmp_path / "tables"
    shutil.copytree(TABLES, target)
    return target


def _rewrite(path: Path, old: str, new: str) -> None:
    raw = path.read_text(encoding="utf-8-sig")
    assert old in raw, f"в {path.name} нет {old!r}"
    path.write_text(raw.replace(old, new, 1), encoding="utf-8-sig")


def test_every_table_has_known_columns_and_tags() -> None:
    for spec in TABLE_SPECS:
        rows = read_table(spec, TABLES)
        assert rows, spec.filename
        assert {row["data_tag"] for row in rows} <= {TAG_REAL, TAG_PREVIEW}, spec.filename


def test_real_rows_are_the_published_grid() -> None:
    _, summary = build_overlay(TABLES, BASE)

    assert summary.real["nominations"] == 15
    assert summary.real["judges"] == 5
    assert set(summary.real) == {spec.section for spec in TABLE_SPECS}


def test_preview_rows_fill_the_catalog() -> None:
    data, summary = build_overlay(TABLES, BASE)

    assert summary.preview["studios"] == 12
    assert summary.preview["participants"] == 89
    # Демо-сетки блоков больше нет: время блоков 2026 опубликовано афишами,
    # и примеры в листе «Расписание» дублировали бы подтверждённую сетку.
    assert summary.preview["blocks"] == 0
    assert "blocks" not in data
    assert summary.preview["performances"] == 31
    for section in ("studios", "participants", "performances"):
        assert all(row["demo"] is True for row in data[section]), section


def test_timing_patches_only_touch_time() -> None:
    """Патч времени номинации — только границы: название и источник остаются в базе."""

    base = yaml.safe_load(BASE.read_text(encoding="utf-8"))
    overlay = {
        "blocks": [
            {
                "slug": "demo-block",
                "day": 1,
                "title": "Демо-блок",
                "starts_at": "10:00",
                "ends_at": "12:00",
                "stage": "Сцена",
                "nominations": ["best-solo-kids"],
                "note": None,
            }
        ],
        "performances": [
            {"slug": "p1", "nomination": "best-solo-kids", "scheduled_at": "2026-12-12T10:10:00"},
            {"slug": "p2", "nomination": "best-solo-kids", "scheduled_at": "2026-12-12T11:20:00"},
        ],
    }

    patches = timing_patches(base, overlay)

    assert [row["slug"] for row in patches] == ["best-solo-kids"]
    assert all(set(row) == {"slug", "starts_at", "ends_at"} for row in patches)
    assert patches[0]["starts_at"] == "10:10"
    assert patches[0]["ends_at"] == "11:30", "конец — последний выход плюс 10 минут"


def test_overlay_is_ignored_without_the_flag() -> None:
    plain = load_edition(BASE).edition
    preview = load_edition(BASE, preview=True).edition

    assert not plain.studios and not plain.participants and not plain.performances
    # Сетка блоков — подтверждённая (афиши 261 и 262), overlay её не подменяет.
    assert [block.slug for block in plain.blocks] == [
        "day1-championship",
        "day2-kids-teams",
        "day2-adults-teams",
    ]
    assert not plain.nomination_index["best-kids"].has_timing

    assert len(preview.studios) == 12
    assert len(preview.participants) == 89
    assert len(preview.performances) == 31
    assert [block.slug for block in preview.blocks] == [block.slug for block in plain.blocks]
    kids = preview.nomination_index["best-kids"]
    assert kids.name == "БЕСТ ЗАРУБА КИДС", "патч не должен менять подтверждённое название"
    assert kids.starts_at is None and kids.ends_at is None


def test_written_overlay_loads_and_drops(tmp_path: Path, venues) -> None:
    target = tmp_path / "2026.yaml"
    shutil.copyfile(BASE, target)
    data, _ = build_overlay(TABLES, BASE)
    written = write_overlay(data, overlay_dir(target))

    assert written and all(path.is_file() for path in written)
    edition = load_edition(target, venues, preview=True).edition
    assert len(edition.performances) == 31

    removed = drop_preview(overlay_dir(target))

    assert removed and not overlay_dir(target).exists()
    assert not load_edition(target, venues, preview=True).edition.performances


def test_write_removes_stale_overlay_files(tmp_path: Path) -> None:
    data, _ = build_overlay(TABLES, BASE)
    out_dir = tmp_path / "2026.d"
    out_dir.mkdir()
    stale = out_dir / "stale.yaml"
    stale.write_text("stale: []\n", encoding="utf-8")

    written = write_overlay(data, out_dir)

    assert stale not in written
    assert not stale.exists()
    assert drop_preview(tmp_path / "missing") == []


def test_dry_run_does_not_create_files(tmp_path: Path) -> None:
    data, _ = build_overlay(TABLES, BASE)
    out_dir = tmp_path / "2026.d"

    paths = write_overlay(data, out_dir, dry_run=True)

    assert paths and not out_dir.exists()


def test_real_row_mismatch_is_reported(tmp_path: Path) -> None:
    tables = _tables_copy(tmp_path)
    _rewrite(tables / "nominations.csv", "БЕСТ ЗАРУБА БЕЙБИ", "БЕСТ ЗАРУБА БЕЙБИ 3000")

    with pytest.raises(TableError, match="расходится с YAML"):
        build_overlay(tables, BASE)


def test_unknown_table_column_is_reported(tmp_path: Path) -> None:
    tables = _tables_copy(tmp_path)
    path = tables / "studios.csv"
    with path.open(encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle, delimiter=";"))
    rows[0].append("mystery")
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";", lineterminator="\n")
        writer.writerows(rows)

    with pytest.raises(TableError, match="шапка"):
        read_table(TABLE_SPECS[0], tables)


def test_bad_tag_and_duplicate_slug_are_reported(tmp_path: Path) -> None:
    tables = _tables_copy(tmp_path)
    _rewrite(tables / "studios.csv", "preview", "demo")

    with pytest.raises(TableError, match="data_tag"):
        read_table(TABLE_SPECS[0], tables)

    again = _tables_copy(tmp_path / "again")
    path = again / "studios.csv"
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    path.write_text("\n".join([*lines, lines[1]]) + "\n", encoding="utf-8-sig")

    with pytest.raises(TableError, match="повторяется"):
        read_table(TABLE_SPECS[0], again)


def test_cli_check_write_and_drop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_dir = tmp_path / "2026.d"
    alerts_out = tmp_path / "alerts.yaml"
    scores_out = tmp_path / "scores.yaml"

    assert main(["--check", "--tables-dir", str(TABLES), "--base", str(BASE)]) == 0
    assert "real: 23, preview: 138" in capsys.readouterr().out

    # Файлы оповещений и оценок пишутся в tmp, а не в боевой content/:
    # иначе тест перезаписывал бы их ответами листа.
    args = [
        "--tables-dir",
        str(TABLES),
        "--base",
        str(BASE),
        "--out-dir",
        str(out_dir),
        "--alerts-out",
        str(alerts_out),
        "--scores-out",
        str(scores_out),
    ]
    assert main(args) == 0
    assert out_dir.is_dir()

    assert main(["--check", *args]) == 0
    (out_dir / "studios.yaml").write_text("studios: []\n", encoding="utf-8")
    assert main(["--check", *args]) == 1

    assert main(["--drop-preview", "--out-dir", str(out_dir)]) == 0
    assert not out_dir.exists()


def test_cache_separates_preview_from_public(preview_settings: Settings) -> None:
    public_settings = preview_settings.model_copy(update={"preview_enabled": False})
    public = load_site(public_settings)[0].edition
    preview = load_site(preview_settings)[0].edition

    assert public.studios == [] and public.performances == []
    assert len(preview.studios) == 12 and len(preview.performances) == 31


def test_overlay_patch_keeps_the_base_file_untouched(tmp_path: Path) -> None:
    raw: dict[str, object] = {"studios": [{"slug": "a", "name": "Исходное", "city": "Тюмень"}]}
    path = tmp_path / "2026.d" / "studios.yaml"

    merged = merge_overlay(raw, [(path, {"studios": [{"slug": "a", "name": "Новое"}]})])

    assert raw["studios"] == [{"slug": "a", "name": "Исходное", "city": "Тюмень"}]
    assert merged["studios"] == [{"slug": "a", "name": "Новое", "city": "Тюмень"}]


def test_overlay_errors_name_the_file(tmp_path: Path) -> None:
    path = tmp_path / "2026.d" / "bad.yaml"

    with pytest.raises(ContentError, match="нельзя добавить"):
        merge_overlay({"studios": []}, [(path, {"venues": []})])
    with pytest.raises(ContentError, match="должен быть списком"):
        merge_overlay({"studios": []}, [(path, {"studios": {}})])
    with pytest.raises(ContentError, match="нужен slug"):
        merge_overlay({"studios": []}, [(path, {"studios": [{"name": "без слага"}]})])
    with pytest.raises(ContentError, match="строка повторяется"):
        merge_overlay(
            {"studios": []},
            [(path, {"studios": [{"slug": "a"}, {"slug": "a"}]})],
        )


def test_cli_reports_a_broken_table(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tables = _tables_copy(tmp_path)
    _rewrite(tables / "participants.csv", "preview", "demo")

    assert main(["--check", "--tables-dir", str(tables), "--base", str(BASE)]) == 1
    assert "ОШИБКА" in capsys.readouterr().err


def _block(start: str = "10:00", end: str = "12:00", nominations: tuple[str, ...] = ("x",)) -> dict:
    return {
        "slug": "b",
        "starts_at": start,
        "ends_at": end,
        "nominations": list(nominations),
    }


def _show(nomination: str = "x", when: str = "10:30") -> dict:
    return {"slug": "p", "nomination": nomination, "scheduled_at": f"2026-12-12T{when}:00+05:00"}


def test_timing_requires_shows_and_block_window() -> None:
    with pytest.raises(TableError, match="нет выступлений"):
        timing_patches({"nominations": []}, {"blocks": [_block()]})

    outside = {"performances": [_show(when="13:00")], "blocks": [_block()]}
    with pytest.raises(TableError, match="вне блока"):
        timing_patches({"nominations": []}, outside)

    empty = {"performances": [_show(when="10:00")], "blocks": [_block("10:00", "10:00")]}
    with pytest.raises(TableError, match="пустое окно"):
        timing_patches({"nominations": []}, empty)

    with pytest.raises(TableError, match="не время"):
        timing_patches({"nominations": []}, {"blocks": [_block("утро", "12:00")]})
    with pytest.raises(TableError, match="не дата-время"):
        timing_patches(
            {"nominations": []},
            {
                "performances": [{"slug": "p", "nomination": "x", "scheduled_at": "завтра"}],
                "blocks": [_block()],
            },
        )


def test_timing_skips_published_and_repeated_nominations() -> None:
    base = {"nominations": [{"slug": "x", "starts_at": "09:00"}]}
    overlay = {"performances": [_show()], "blocks": [_block(), _block()]}

    assert timing_patches(base, overlay) == []


def test_read_table_rejects_missing_empty_and_header_only(tmp_path: Path) -> None:
    spec = TABLE_SPECS[0]
    path = tmp_path / spec.filename

    with pytest.raises(TableError, match="не найден"):
        read_table(spec, tmp_path)

    path.write_text("", encoding="utf-8")
    with pytest.raises(TableError, match="пуста"):
        read_table(spec, tmp_path)

    path.write_text(";".join(spec.columns) + "\n", encoding="utf-8")
    with pytest.raises(TableError, match="нет ни одной строки"):
        read_table(spec, tmp_path)


def test_read_table_rejects_an_empty_slug(tmp_path: Path) -> None:
    spec = TABLE_SPECS[0]
    path = tmp_path / spec.filename
    row = dict.fromkeys(spec.columns, "")
    row["data_tag"] = TAG_PREVIEW
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=spec.columns, delimiter=";")
        writer.writeheader()
        writer.writerow(row)

    with pytest.raises(TableError, match="пустой slug"):
        read_table(spec, tmp_path)


def test_real_rows_must_cover_the_yaml_and_parse(tmp_path: Path) -> None:
    tables = _tables_copy(tmp_path)
    lines = (tables / "nominations.csv").read_text(encoding="utf-8-sig").splitlines()
    (tables / "nominations.csv").write_text("\n".join([lines[0], *lines[2:]]), encoding="utf-8")
    with pytest.raises(TableError, match="не совпадают"):
        build_overlay(tables, BASE)

    again = _tables_copy(tmp_path / "again")
    _rewrite(again / "nominations.csv", "team;3-6", "team;99-100")
    with pytest.raises(TableError, match="age_group"):
        build_overlay(again, BASE)


def test_base_file_errors_are_reported(tmp_path: Path) -> None:
    with pytest.raises(TableError, match="не найден"):
        build_overlay(TABLES, tmp_path / "none.yaml")

    broken = tmp_path / "broken.yaml"
    broken.write_text("- не выпуск\n", encoding="utf-8")
    with pytest.raises(TableError, match="ожидался YAML-объект"):
        build_overlay(TABLES, broken)

    with pytest.raises(TableError, match="не список"):
        _base_rows({"nominations": {}}, "nominations", broken)


def test_broken_references_stop_the_overlay(tmp_path: Path) -> None:
    tables = _tables_copy(tmp_path)
    _rewrite(tables / "performances.csv", ";a-k;", ";nobody;")

    with pytest.raises(TableError):
        build_overlay(tables, BASE)


@pytest.fixture(scope="module")
def preview_settings(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    content = tmp_path_factory.mktemp("preview") / "content"
    shutil.copytree(REPO_ROOT / "content", content)
    data, _ = build_overlay(TABLES, BASE)
    write_overlay(data, overlay_dir(content / "editions" / "2026.yaml"))
    return Settings(
        content_dir=content / "editions",
        venues_file=content / "venues.yaml",
        glossary_file=content / "glossary.yaml",
        faq_file=content / "faq.yaml",
        history_file=content / "history.yaml",
        photos_file=content / "photos.yaml",
        results_dir=content / "results",
        preview_enabled=True,
    )


@pytest.fixture(scope="module")
def preview_client(preview_settings: Settings) -> TestClient:
    with TestClient(create_app(preview_settings)) as client:
        yield client


def test_preview_pages_are_filled(preview_client: TestClient) -> None:
    pages = (
        "/",
        "/event",
        "/schedule",
        "/judges",
        "/participants",
        "/participants/lisa",
        "/performances",
        "/performances/perf-day2-exp-01",
        "/studios",
        "/studios/pechat-tantsa",
        "/results",
    )

    for path in pages:
        response = preview_client.get(path)
        assert response.status_code == 200, path
        assert "None" not in response.text, path

    home = preview_client.get("/").text
    assert "предпросмотр" in home
    assert 'content="noindex, nofollow"' in home
    filtered = preview_client.get("/participants?page=2").text
    assert 'content="noindex, nofollow"' in filtered

    schedule = preview_client.get("/schedule").text
    assert 'id="block-day1-championship"' in schedule
    assert 'id="block-day2-adults-teams"' in schedule
    assert "17:00–20:30" in schedule
    assert "пример" in schedule
    assert "тайминг уточняется" not in schedule

    assert "Белый шум" in preview_client.get("/performances?page=2").text
    assert "ЮБИЛЕЙНАЯ ЗАРУБА 2025" in preview_client.get("/results").text


@pytest.mark.parametrize("encoding", ("utf-8", "utf-8-sig", "cp1251"))
def test_read_table_accepts_real_world_encodings(tmp_path: Path, encoding: str) -> None:
    """UTF-8 без BOM, UTF-8 с BOM и Windows-1251 — три реальных выгрузки.

    Русский Excel сохраняет CSV в cp1251, «Блокнот» и Google Sheets — в UTF-8;
    падать с `UnicodeDecodeError` на нормальной таблице контент-менеджера нельзя.
    """

    tables = _tables_copy(tmp_path)
    path = tables / "studios.csv"
    text = path.read_text(encoding="utf-8-sig")
    path.write_bytes(text.encode(encoding))

    rows = read_table(TABLE_SPECS[0], tables)

    assert len(rows) == 12
    assert rows[0]["slug"] == "pechat-tantsa"
    assert rows[0]["name"] == "«Печать танца»"


def test_utf16_table_is_rejected_with_a_clear_error(tmp_path: Path) -> None:
    """UTF-16 не поддерживаем, но говорим об этом, а не показываем стектрейс."""

    tables = _tables_copy(tmp_path)
    path = tables / "studios.csv"
    text = path.read_text(encoding="utf-8-sig")
    path.write_bytes(text.encode("utf-16"))

    with pytest.raises(TableError, match="UTF-16"):
        read_table(TABLE_SPECS[0], tables)


def test_headers_and_cells_are_trimmed_and_blank_lines_skipped(tmp_path: Path) -> None:
    """«Грязная» таблица: пробелы вокруг шапки и клеток, пустые строки."""

    spec = TABLE_SPECS[0]
    path = tmp_path / spec.filename
    header = " ; ".join(f"  {name}  " for name in spec.columns)
    path.write_text(
        "\n".join(
            [
                header,
                "",
                "   ",
                "  studio-x  ;  Студия X  ;  Тюмень  ;  ;  ;  preview  ",
                "",
            ]
        ),
        encoding="utf-8",
    )

    rows = read_table(spec, tmp_path)

    assert rows == [
        {
            "slug": "studio-x",
            "name": "Студия X",
            "city": "Тюмень",
            "vk_url": "",
            "demo": "",
            "data_tag": "preview",
        }
    ]


def test_duplicate_slug_names_the_sheet_and_keeps_the_overlay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Дубль ключа — ошибка валидации, а не повод перезаписать готовый overlay."""

    tables = _tables_copy(tmp_path)
    base = tmp_path / "2026.yaml"
    shutil.copyfile(BASE, base)
    out_dir = overlay_dir(base)
    data, _ = build_overlay(tables, base)
    written = write_overlay(data, out_dir)
    before = {path.name: path.read_bytes() for path in written}
    assert before

    path = tables / "studios.csv"
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    path.write_text("\n".join([*lines, lines[1]]) + "\n", encoding="utf-8")

    assert main(["--tables-dir", str(tables), "--base", str(base)]) == 1
    stderr = capsys.readouterr().err

    assert "studios.csv" in stderr, "ошибка не называет лист"
    assert "slug «pechat-tantsa» повторяется" in stderr, "ошибка не называет ключ"
    assert re.search(r"впервые в строке \d+", stderr), "нет номера первой строки"
    assert {path.name: path.read_bytes() for path in written} == before, (
        "невалидная таблица перезаписала существующий overlay"
    )


def test_media_and_commerce_come_from_tables() -> None:
    """Листы `media.csv` и `commerce.csv` дают overlay, который читает модель."""

    overlay, summary = build_overlay(TABLES, BASE)

    assert summary.preview["media"] == 3
    assert summary.preview["commerce"] == 3
    assert [row["slug"] for row in overlay["media"]] == [
        "teaser-2026",
        "photos-2025-season",
        "stream-final-2026",
    ]

    base = yaml.safe_load(BASE.read_text(encoding="utf-8"))
    edition = Edition.model_validate(merge_overlay(base, [(BASE, overlay)]))
    assert {item.kind.value for item in edition.media} == {"video", "photo", "stream"}
    partner = next(item for item in edition.commerce if item.category.value == "partner")
    assert partner.price is None
    assert partner.erid == "2VtzqwXp4Cd"


def test_media_table_header_is_checked(tmp_path: Path) -> None:
    """Лишняя колонка в новой таблице — ошибка с именем листа, а не тихий пропуск."""

    tables = _tables_copy(tmp_path)
    _rewrite(tables / "media.csv", "meta;", "meta;extra;")

    with pytest.raises(TableError, match="шапка не совпадает"):
        build_overlay(tables, BASE)


# --- Листы из Google Таблиц -------------------------------------------------
#
# Сеть в тестах не нужна: подменяем `_opener` — ровно ту функцию, которой
# `fetch_sheet_text` по умолчанию качает URL. Так проверяются и успешная
# выгрузка, и HTML вместо CSV, и таймаут, и то, что при сбое локальные файлы
# остаются прежними.


def _sheet_map() -> dict[str, str]:
    """Карта листов, как её пишет владелец: раздел → gid."""
    return {spec.section: str(index) for index, spec in enumerate(TABLE_SPECS)}


def _google_csv(spec: TableSpec, tables: Path) -> bytes:
    """Как отдаёт Google: разделитель `,`, UTF-8 без BOM."""
    with (tables / spec.filename).open(encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle, delimiter=";"))
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    return buffer.getvalue().encode("utf-8")


def _payloads(tables: Path, **override: bytes) -> dict[str, bytes]:
    payloads = {spec.filename: _google_csv(spec, tables) for spec in TABLE_SPECS}
    payloads.update(override)
    return payloads


def _by_url(
    urls: dict[str, str], payloads: dict[str, bytes | Exception]
) -> dict[str, bytes | Exception]:
    """Адреса экспорта → ответы: подменять `urlopen` удобнее по URL."""
    return {urls[filename]: value for filename, value in payloads.items()}


def _responder(payloads: dict[str, bytes | Exception]):
    """Подмена `urlopen`: адрес → байты ответа или исключение."""

    def opener(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        value = payloads[request.full_url]
        if isinstance(value, Exception):
            raise value
        return io.BytesIO(value)

    return opener


def _constant_opener(payload: bytes):
    def opener(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        return io.BytesIO(payload)

    return opener


def _google_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Переменные окружения «как на сервере» плюс адреса листов для подмены."""
    monkeypatch.setenv(SHEETS_MAP_ENV, json.dumps(_sheet_map()))
    monkeypatch.setenv(SHEETS_ID_ENV, "spreadsheet-id")
    return sheet_sources()


def test_sheet_export_url_is_the_public_csv_export() -> None:
    assert sheet_export_url("abc", "0") == (
        "https://docs.google.com/spreadsheets/d/abc/export?format=csv&gid=0"
    )


def test_sheet_sources_build_export_urls_from_env() -> None:
    env = {SHEETS_ID_ENV: "spreadsheet-id", SHEETS_MAP_ENV: json.dumps(_sheet_map())}

    sources = sheet_sources(env)

    assert set(sources) == {spec.filename for spec in TABLE_SPECS}
    assert sources["blocks.csv"].endswith("/spreadsheet-id/export?format=csv&gid=2")
    assert sources["commerce.csv"].endswith("gid=7")


def test_write_overlay_includes_media_and_commerce(tmp_path: Path) -> None:
    overlay, _ = build_overlay(TABLES, BASE)

    written = write_overlay(overlay, tmp_path / "2026.d")

    assert {"media.yaml", "commerce.yaml"} <= {path.name for path in written}


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({SHEETS_ID_ENV: "spreadsheet-id"}, SHEETS_MAP_ENV),
        ({SHEETS_MAP_ENV: "{blocks: 0"}, "не JSON"),
        ({SHEETS_MAP_ENV: json.dumps(["blocks"])}, "объект"),
        ({SHEETS_MAP_ENV: json.dumps({**_sheet_map(), "bogus": "1"})}, "bogus"),
        ({SHEETS_MAP_ENV: json.dumps({"blocks": "0"})}, "nominations"),
        ({SHEETS_MAP_ENV: json.dumps(_sheet_map())}, SHEETS_ID_ENV),
    ],
)
def test_sheet_sources_name_what_is_wrong_in_the_configuration(
    env: dict[str, str], message: str
) -> None:
    with pytest.raises(TableError, match=re.escape(message)):
        sheet_sources(env)


def test_fetch_sheets_reads_every_export() -> None:
    env = {SHEETS_ID_ENV: "spreadsheet-id", SHEETS_MAP_ENV: json.dumps(_sheet_map())}
    urls = sheet_sources(env)

    texts = fetch_sheets(urls, opener=_responder(_by_url(urls, _payloads(TABLES))))

    assert set(texts) == {spec.filename for spec in TABLE_SPECS}
    overlay, summary = build_overlay(TABLES, BASE, texts=texts)
    assert summary.preview["studios"] == 12
    assert [row["slug"] for row in overlay["media"]] == [
        "teaser-2026",
        "photos-2025-season",
        "stream-final-2026",
    ]


def test_fetch_sheet_text_has_a_ten_second_timeout() -> None:
    """Таймаут не «когда-нибудь»: без него `--from-sheets` в CI висит до отмены."""

    assert DEFAULT_SHEETS_TIMEOUT == 10
    seen: list[float] = []

    def opener(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        seen.append(timeout)
        return io.BytesIO(b"slug,name\na,b\n")

    fetch_sheet_text("https://example.test/x.csv", opener=opener)

    assert seen == [DEFAULT_SHEETS_TIMEOUT]


def test_html_instead_of_csv_names_the_shared_link() -> None:
    """Закрытая таблица отвечает HTML-страницей входа — говорим это словами."""

    html = b"<!DOCTYPE html><html><body>Sign in</body></html>"

    with pytest.raises(TableError, match="HTML") as raised:
        fetch_sheet_text("https://example.test/x.csv", opener=_constant_opener(html))

    assert "Доступ по ссылке" in str(raised.value)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (TimeoutError("timed out"), "10"),
        (urllib.error.URLError(TimeoutError("timed out")), "10"),
        (urllib.error.URLError("нет маршрута"), "сетевая ошибка"),
        (urllib.error.HTTPError("https://example.test/x.csv", 403, "Forbidden", {}, None), "403"),
        (
            urllib.error.HTTPError("https://example.test/x.csv", 404, "Gone", {}, None),
            "лист не найден",
        ),
        (urllib.error.HTTPError("https://example.test/x.csv", 500, "Ouch", {}, None), "500"),
    ],
)
def test_network_failures_are_reported_per_sheet(error: Exception, message: str) -> None:
    url = "https://example.test/blocks.csv"

    with pytest.raises(TableError, match=message) as raised:
        fetch_sheets({"blocks.csv": url}, opener=_responder({url: error}))

    assert "blocks.csv" in str(raised.value), "ошибка не называет лист"


def test_empty_export_is_an_error_not_an_empty_overlay() -> None:
    with pytest.raises(TableError, match="пустой"):
        fetch_sheet_text("https://example.test/x.csv", opener=_constant_opener(b"\n"))


def test_from_sheets_rewrites_tables_and_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Успешная выгрузка: локальные CSV и overlay получают данные из таблицы."""

    tables = _tables_copy(tmp_path)
    out_dir = tmp_path / "2026.d"
    urls = _google_env(monkeypatch)
    renamed = _google_csv(TABLE_SPECS[0], TABLES).replace(
        "«Печать танца»".encode(), "«Печать танца 2.0»".encode()
    )
    payloads = _payloads(TABLES, **{"studios.csv": renamed})
    monkeypatch.setattr(sync_tables_module, "_opener", _responder(_by_url(urls, payloads)))

    args = [
        "--from-sheets",
        "--tables-dir",
        str(tables),
        "--base",
        str(BASE),
        "--out-dir",
        str(out_dir),
    ]
    assert main(args) == 0

    assert "Google Таблиц" in capsys.readouterr().out
    assert "Печать танца 2.0" in (tables / "studios.csv").read_text(encoding="utf-8")
    assert "Печать танца 2.0" in (out_dir / "studios.yaml").read_text(encoding="utf-8")
    # Обновлённая таблица читается тем же загрузчиком, comma-разделитель не мешает.
    _, summary = build_overlay(tables, BASE)
    assert summary.preview["studios"] == 12


def _snapshot(directory: Path, pattern: str) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(directory.glob(pattern))}


def test_from_sheets_keeps_old_data_when_a_sheet_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Атомарность: один недоступный лист — и ни CSV, ни overlay не тронуты."""

    tables = _tables_copy(tmp_path)
    base = tmp_path / "2026.yaml"
    shutil.copyfile(BASE, base)
    out_dir = overlay_dir(base)
    data, _ = build_overlay(tables, base)
    write_overlay(data, out_dir)
    before_tables = _snapshot(tables, "*.csv")
    before_overlay = _snapshot(out_dir, "*.yaml")
    assert before_tables and before_overlay

    urls = _google_env(monkeypatch)
    payloads = _payloads(TABLES)
    payloads["judges.csv"] = TimeoutError("timed out")
    monkeypatch.setattr(sync_tables_module, "_opener", _responder(_by_url(urls, payloads)))

    assert main(["--from-sheets", "--tables-dir", str(tables), "--base", str(base)]) == 1

    assert "judges.csv" in capsys.readouterr().err
    assert _snapshot(tables, "*.csv") == before_tables
    assert _snapshot(out_dir, "*.yaml") == before_overlay


def test_from_sheets_keeps_old_data_when_a_sheet_fails_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Скачалось, но шапка не по модели: старые данные остаются на месте."""

    tables = _tables_copy(tmp_path)
    out_dir = tmp_path / "2026.d"
    before_tables = _snapshot(tables, "*.csv")
    urls = _google_env(monkeypatch)
    broken = _google_csv(TABLE_SPECS[0], TABLES).replace(b"city,vk_url", b"city", 1)
    payloads = _payloads(TABLES, **{"studios.csv": broken})
    monkeypatch.setattr(sync_tables_module, "_opener", _responder(_by_url(urls, payloads)))

    args = [
        "--from-sheets",
        "--tables-dir",
        str(tables),
        "--base",
        str(BASE),
        "--out-dir",
        str(out_dir),
    ]
    assert main(args) == 1

    assert "шапка" in capsys.readouterr().err
    assert _snapshot(tables, "*.csv") == before_tables
    assert not out_dir.exists(), "overlay не должен появиться из невалидной выгрузки"


def test_from_sheets_check_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--check` с `--from-sheets` — проверка выгрузки без записи."""

    tables = _tables_copy(tmp_path)
    base = tmp_path / "2026.yaml"
    shutil.copyfile(BASE, base)
    out_dir = overlay_dir(base)
    data, _ = build_overlay(tables, base)
    write_overlay(data, out_dir)
    before_tables = _snapshot(tables, "*.csv")
    urls = _google_env(monkeypatch)
    monkeypatch.setattr(sync_tables_module, "_opener", _responder(_by_url(urls, _payloads(TABLES))))

    args = ["--from-sheets", "--check", "--tables-dir", str(tables), "--base", str(base)]
    assert main(args) == 0

    assert _snapshot(tables, "*.csv") == before_tables


def test_from_sheets_without_configuration_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Флаг без переменных не должен «молча работать» на старых CSV."""

    monkeypatch.delenv(SHEETS_MAP_ENV, raising=False)
    monkeypatch.delenv(SHEETS_ID_ENV, raising=False)

    assert main(["--from-sheets", "--tables-dir", str(_tables_copy(tmp_path))]) == 1
    assert SHEETS_MAP_ENV in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "   ", None, True, {"gid": 1}])
def test_sheet_sources_reject_an_empty_sheet_value(value: object) -> None:
    mapping: dict[str, object] = {**_sheet_map(), "blocks": value}

    with pytest.raises(TableError, match="пустое значение"):
        sheet_sources({SHEETS_MAP_ENV: json.dumps(mapping)})


def test_build_overlay_notices_a_missing_sheet() -> None:
    """Неполная выгрузка не должна собирать overlay из остатков."""

    texts = {spec.filename: _google_csv(spec, TABLES).decode() for spec in TABLE_SPECS}
    del texts["nominations.csv"]

    with pytest.raises(TableError, match="nominations.csv"):
        build_overlay(TABLES, BASE, texts=texts)


# --- Русская мастер-таблица, оценки судей и книга для организаторов ---------
#
# Мастер-таблицу заполняет человек, а не контент-менеджер: шапка русская,
# вторая строка — подсказка, списки — выпадающие. Проверяется всё, на чём
# организатор может споткнуться: подсказка вместо данных, «да» вместо «true»
# и главное правило — строка без `ДА` не публикуется ни при каких условиях.

EVENT_NOW = datetime(2026, 11, 18, 10, 0, tzinfo=ZoneInfo("Asia/Yekaterinburg"))


def _spec(section: str) -> TableSpec:
    return next(item for item in TABLE_SPECS if item.section == section)


def _titles(section: str, columns: tuple[str, ...]) -> list[str]:
    return [COLUMN_TITLES[section][column] for column in columns]


def _hints(section: str, columns: tuple[str, ...]) -> list[str]:
    return [COLUMN_HINTS[section][column] for column in columns]


def _csv_text(header: list[str], rows: list[list[str]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue()


def test_russian_header_and_hint_row_are_read(tmp_path: Path) -> None:
    spec = _spec("studios")
    header = _titles("studios", spec.columns)
    header[0] = "slug"  # смешанная шапка: косметика не повод падать
    (tmp_path / spec.filename).write_bytes(
        _csv_text(
            header,
            [
                _hints("studios", spec.columns),
                ["pechat-tantsa", "«Печать танца»", "Тюмень", "", "нет", "подтверждено"],
                ["demo-studio", "Демо-студия", "Тюмень", "", "да", "пример"],
            ],
        ).encode("utf-8-sig")
    )

    rows = read_table(spec, tmp_path)

    assert [row["slug"] for row in rows] == ["pechat-tantsa", "demo-studio"]
    assert (rows[0]["data_tag"], rows[0]["demo"]) == (TAG_REAL, "false")
    assert (rows[1]["data_tag"], rows[1]["demo"]) == (TAG_PREVIEW, "true")


def test_two_headers_for_one_column_are_named(tmp_path: Path) -> None:
    spec = _spec("studios")
    (tmp_path / spec.filename).write_text(
        _csv_text(["slug", *_titles("studios", spec.columns)], []), encoding="utf-8-sig"
    )

    with pytest.raises(TableError, match="две колонки"):
        read_table(spec, tmp_path)


def test_alerts_accept_russian_headers_and_hint_row(tmp_path: Path) -> None:
    path = tmp_path / "alerts.csv"
    raw = _csv_text(
        _titles("alerts", ALERT_COLUMNS),
        [
            _hints("alerts", ALERT_COLUMNS),
            [
                "shift-kids",
                "Опубликовать",
                "Перенос детского блока",
                "Детский блок начинается позже: точное время — в расписании.",
                "schedule",
                "да",
            ],
        ],
    )

    alerts = parse_alerts(raw, path)

    assert len(alerts) == 1
    assert alerts[0].status is AlertStatus.SEND
    assert alerts[0].urgent is True
    assert alerts[0].link_slug == "schedule"


def _scores_raw(rows: list[list[str]]) -> str:
    return _csv_text(_titles("scores", SCORE_COLUMNS), [_hints("scores", SCORE_COLUMNS), *rows])


def test_scores_sheet_publishes_only_confirmed_rows(tmp_path: Path) -> None:
    raw = _scores_raw(
        [
            ["perf-1", "best-solo-kids", "«Печать танца»", "А. К.", "34,0", "1", "ДА"],
            ["perf-2", "best-solo-kids", "«Печать танца»", "Л. В.", "29,5", "2", "нет"],
            ["perf-3", "best-solo-kids", "«Печать танца»", "Д. Ш.", "12", "", ""],
        ]
    )

    feed = parse_scores(raw, Path(SCORES_FILENAME), edition=2026, now=EVENT_NOW)

    assert [row.participant for row in feed.rows] == ["А. К."]
    assert feed.rows[0].score == 34.0
    assert feed.rows[0].place == 1
    assert feed.published == feed.rows
    assert (feed.edition, feed.updated_at) == (2026, EVENT_NOW)


def test_unconfirmed_row_stays_unpublished_even_in_the_file_model() -> None:
    feed = ScoreFeed(
        edition=2026,
        updated_at=EVENT_NOW,
        rows=[
            JudgeScore(nomination="best-solo-kids", participant="А. К.", score=34.0, place=1),
            JudgeScore(
                nomination="best-solo-kids",
                participant="Л. В.",
                score=29.5,
                place=2,
                published=True,
            ),
        ],
    )

    assert [row.participant for row in feed.published] == ["Л. В."]


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (["perf-1", "best-solo-kids", "", "А. К.", "тридцать", "1", "ДА"], "не число"),
        (["perf-1", "best-solo-kids", "", "А. К.", "30", "первое", "ДА"], "место"),
        (["perf-1", "best-solo-kids", "", "А. К.", "30", "1", "может быть"], "Опубликовать"),
        (["perf-1", "best-solo-kids", "", "", "30", "1", "ДА"], "participant"),
    ],
)
def test_scores_sheet_names_the_bad_cell(tmp_path: Path, row: list[str], message: str) -> None:
    path = tmp_path / SCORES_FILENAME

    with pytest.raises(TableError, match=message):
        parse_scores(_scores_raw([row]), path, edition=2026, now=EVENT_NOW)


def test_template_scores_are_drafts_only() -> None:
    """Шаблон едет в репозиторий с «нет»: примеры не должны стать публикацией."""

    feed = read_scores(TABLES, edition=2026, now=EVENT_NOW)

    assert feed.rows == []
    assert feed.published == []


def _published_feed() -> ScoreFeed:
    return ScoreFeed(
        edition=2026,
        updated_at=EVENT_NOW,
        rows=[
            JudgeScore(
                nomination="best-solo-kids",
                participant="А. К.",
                studio="«Печать танца»",
                score=34.0,
                place=1,
                published=True,
            ),
            JudgeScore(
                nomination="best-solo-kids",
                participant="Л. В.",
                studio="«Печать танца»",
                score=31.5,
                place=2,
                published=True,
            ),
        ],
    )


def test_confirmed_scores_reach_the_results_page(content_settings: Settings) -> None:
    # В копии контента лежит боевой scores.yaml с официальными итогами: пишем свой фид.
    content_settings.scores_file.unlink(missing_ok=True)
    write_scores(_published_feed(), content_settings.scores_file)

    with TestClient(create_app(content_settings)) as client:
        html = client.get("/results").text

    assert "Оценки судей 2026" in html
    assert "А. К." in html
    assert "31,5" in html
    assert "БЕСТ ЗАРУБА СОЛО ДЕТИ" in html


def test_scores_source_ids_are_rendered_as_the_primary_source(
    content_settings: Settings,
) -> None:
    """Подтверждённые строки называют первоисточник выпуска (docs/06 §6.28)."""

    feed = _published_feed().model_copy(update={"source_ids": ["vk-results-day1"]})
    write_scores(feed, content_settings.scores_file)

    with TestClient(create_app(content_settings)) as client:
        html = client.get("/results").text

    assert "Первоисточник" in html
    assert "https://vk.com/wall-185685166_307" in html


def test_unknown_scores_source_is_rejected(content_settings: Settings) -> None:
    feed = _published_feed().model_copy(update={"source_ids": ["vk-nowhere"]})
    write_scores(feed, content_settings.scores_file)

    with pytest.raises(ContentError, match="неизвестный source_id"):
        load_scores(content_settings)


def test_duplicate_sources_are_rejected() -> None:
    with pytest.raises(ValidationError, match="источник указан дважды"):
        ScoreFeed(
            edition=2026,
            updated_at=EVENT_NOW,
            source_ids=["vk-results-day1", "vk-results-day1"],
        )


def _leveled_feed() -> ScoreFeed:
    return ScoreFeed(
        edition=2026,
        updated_at=EVENT_NOW,
        rows=[
            JudgeScore(
                nomination="best-kids",
                level="beg",
                participant="ЗВЁЗДЫ",
                score=60.0,
                place=1,
                published=True,
            ),
            JudgeScore(
                nomination="best-kids",
                level="pro",
                participant="КАБЛУК",
                score=110.0,
                place=1,
                published=True,
            ),
        ],
    )


def test_scores_with_levels_keep_their_own_places(content_settings: Settings) -> None:
    """БЕГ и ПРО — два зачёта: «1 место» в каждом законно (`docs/06` §6.28)."""

    content_settings.scores_file.unlink(missing_ok=True)
    write_scores(_leveled_feed(), content_settings.scores_file)
    feed = load_scores(content_settings)

    assert feed is not None
    assert sorted(row.place for row in feed.published if row.place is not None) == [1, 1]

    with TestClient(create_app(content_settings)) as client:
        html = client.get("/results").text

    assert 'id="score-best-kids-beg"' in html
    assert 'id="score-best-kids-pro"' in html
    assert '<span class="badge">БЕГ</span>' in html
    assert '<span class="badge">ПРО</span>' in html
    assert html.index('id="score-best-kids-beg"') < html.index('id="score-best-kids-pro"')


def test_scores_level_must_belong_to_nomination(content_settings: Settings) -> None:
    feed = ScoreFeed(
        edition=2026,
        updated_at=EVENT_NOW,
        rows=[
            JudgeScore(
                nomination="best-baby",
                level="beg",
                participant="МАЛЫШИ",
                score=10.0,
                place=1,
                published=True,
            )
        ],
    )
    content_settings.scores_file.unlink(missing_ok=True)
    write_scores(feed, content_settings.scores_file)

    with pytest.raises(ContentError, match="уровня «БЕГ» нет в номинации выпуска"):
        load_scores(content_settings)


def test_places_are_unique_within_one_level(content_settings: Settings) -> None:
    feed = ScoreFeed(
        edition=2026,
        updated_at=EVENT_NOW,
        rows=[
            JudgeScore(
                nomination="best-kids",
                level="beg",
                participant="ЗВЁЗДЫ",
                score=60.0,
                place=1,
                published=True,
            ),
            JudgeScore(
                nomination="best-kids",
                level="beg",
                participant="КАБЛУК",
                score=59.0,
                place=1,
                published=True,
            ),
        ],
    )
    content_settings.scores_file.unlink(missing_ok=True)
    write_scores(feed, content_settings.scores_file)

    with pytest.raises(ContentError, match=r"best-kids \(БЕГ\): место присвоено дважды"):
        load_scores(content_settings)


def test_sheet_does_not_overwrite_official_vk_results(tmp_path: Path) -> None:
    """Официальные итоги ВК (`source_ids`) выгрузка листа не трогает (`docs/06` §6.28)."""

    path = tmp_path / "scores.yaml"
    official = _published_feed().model_copy(update={"source_ids": ["vk-results-day1"]})
    write_scores(official, path)
    before = path.read_text(encoding="utf-8")
    blank = ScoreFeed(edition=2026, updated_at=EVENT_NOW, rows=[])

    assert _check_scores(blank, path) == [], "лист без строк официальные итоги не спорит"
    assert write_scores(blank, path) == path
    assert path.read_text(encoding="utf-8") == before, "файл остался прежним"


def test_draft_scores_create_no_file_and_no_section(content_settings: Settings) -> None:
    draft = ScoreFeed(
        edition=2026,
        updated_at=EVENT_NOW,
        rows=[
            JudgeScore(
                nomination="best-solo-kids",
                participant="А. К.",
                score=34.0,
                place=1,
                published=False,
            )
        ],
    )

    # В копии контента лежит боевой `scores.yaml`: черновик проверяем на пустом месте.
    content_settings.scores_file.unlink(missing_ok=True)
    path = write_scores(draft, content_settings.scores_file)
    assert not path.exists(), "черновик не должен создавать content/scores.yaml"

    with TestClient(create_app(content_settings)) as client:
        html = client.get("/results").text

    assert "Оценки судей 2026" not in html
    assert 'id="scores"' not in html


def _master_xlsx(tmp_path: Path) -> Path:
    """Книга собирается тем же скриптом, что и `docs/templates/*.xlsx`."""

    scripts = REPO_ROOT / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    import export_master_xlsx

    return export_master_xlsx.build_workbook(TABLES, tmp_path / "ZARUBA_2026_MASTER.xlsx")


def test_master_xlsx_has_russian_headers_hints_and_lists(tmp_path: Path) -> None:
    workbook = load_workbook(_master_xlsx(tmp_path))

    assert workbook.sheetnames == [
        "КАК ЗАПОЛНЯТЬ",
        "Расписание",
        "Номинации",
        "Судьи",
        "Студии",
        "Участники",
        "Выступления",
        "Оценки судей",
        "Оповещения",
        "Фото и видео",
        "Мерч и партнеры",
    ]

    scores = workbook["Оценки судей"]
    assert [cell.value for cell in scores[1]] == _titles("scores", SCORE_COLUMNS)
    assert [cell.value for cell in scores[2]] == _hints("scores", SCORE_COLUMNS)
    assert scores.freeze_panes == "A3"
    assert str(scores["A1"].font.color.rgb).endswith("C6F73A")
    assert scores["A2"].font.italic is True

    published = get_column_letter(SCORE_COLUMNS.index("published") + 1)
    rules = {str(rule.sqref): rule.formula1 for rule in scores.data_validations.dataValidation}
    assert rules == {f"{published}3:{published}60": '"ДА,НЕТ"'}

    # Примеры из шаблона остаются черновиками и в книге — организатор видит «НЕТ».
    column = SCORE_COLUMNS.index("published") + 1
    assert {scores.cell(row=row, column=column).value for row in range(3, scores.max_row + 1)} == {
        "НЕТ"
    }


def test_master_xlsx_mirrors_the_tables_and_explains_the_rules(tmp_path: Path) -> None:
    workbook = load_workbook(_master_xlsx(tmp_path))

    studios = workbook["Студии"]
    header = [cell.value for cell in studios[1]]
    rows = read_table(_spec("studios"), TABLES)
    assert studios.max_row == len(rows) + 2, "подсказка не должна попасть в данные"
    assert header == _titles("studios", _spec("studios").columns)
    tag = header.index(COLUMN_TITLES["studios"]["data_tag"]) + 1
    assert {studios.cell(row=row, column=tag).value for row in range(3, studios.max_row + 1)} <= {
        "подтверждено",
        "пример",
    }

    guide = workbook["КАК ЗАПОЛНЯТЬ"]
    assert guide.sheet_view.showGridLines is False
    assert guide["A1"].font.size == 20
    assert guide["A4"].value == "1. Золотые правила"
    assert guide["A4"].font.size == 14
    assert guide["A5"].font.size == 12


def _cells(path: Path) -> dict[str, list[list[str]]]:
    workbook = load_workbook(path)
    return {
        name: [
            ["" if cell.value is None else str(cell.value) for cell in row]
            for row in workbook[name].iter_rows()
        ]
        for name in workbook.sheetnames
    }


def test_committed_master_xlsx_matches_the_script(tmp_path: Path) -> None:
    """Книга в репозитории — вывод скрипта, а не правка руками в Excel.

    Сравниваются значения ячеек, а не байты: zip-контейнер пишет время
    записи файлов, и оно меняется от запуска к запуску при том же содержимом.
    """

    committed = TABLES / "ZARUBA_2026_MASTER.xlsx"

    assert committed.is_file(), "соберите книгу: python scripts/export_master_xlsx.py"
    assert _cells(committed) == _cells(_master_xlsx(tmp_path))
