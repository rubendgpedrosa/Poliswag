"""The scan-area registry, its fences and point-in-polygon classification."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from modules import scan_areas
from tests.fakes import FakeHandle

GEO = Path(__file__).parent.parent / "fixtures" / "geo"


def geojson(name):
    return json.loads((GEO / f"{name}.geojson").read_text())


def square(lat_min, lon_min, lat_max, lon_max):
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [lon_min, lat_min],
                [lon_max, lat_min],
                [lon_max, lat_max],
                [lon_min, lat_max],
                [lon_min, lat_min],
            ]
        ],
    }


def row(key, sort_order, *, active=1, label=None, poracle=None, role=None):
    return {
        "area_key": key,
        "label": label or key.title(),
        "dragonite_area": key,
        "poracle_area": poracle or key,
        "alert_role": role or f"Alertas{key.title()}",
        "sort_order": sort_order,
        "active": active,
    }


# Real town centres, in small synthetic fences (the live Dragonite fences are
# available from the fixtures for the other three areas).
LEIRIA_POINT = (39.7436, -8.8071)
MARINHA_POINT = (39.7574, -8.9319)
MOITA_POINT = (39.70, -8.945)

TWO_AREAS = [row("leiria", 1), row("marinha", 2)]
TWO_FENCES = {
    "leiria": square(39.72, -8.87, 39.80, -8.75),
    "marinha": square(39.72, -8.99, 39.80, -8.92),
}
MOITA_ROW = row("moita", 5)
# The real Moita fence does not reach either synthetic town square.
MOITA_FENCE = geojson("Moita")


@pytest.fixture(autouse=True)
def _own_snapshot():
    """Start from an empty snapshot; the conftest seed is not wanted here."""
    scan_areas.reset()
    yield
    scan_areas.reset()


# ---------------------------------------------------------------------------
# Geometry


def test_point_inside_and_outside_a_polygon():
    moita = scan_areas.normalize_geometry(MOITA_FENCE)
    assert scan_areas.contains(moita, *MOITA_POINT)
    assert not scan_areas.contains(moita, 39.74, -8.80)


def test_hole_is_not_part_of_the_polygon():
    batalha = scan_areas.normalize_geometry(geojson("Batalha"))
    # Centroid of the outer ring: inside the outline, outside the hole.
    assert scan_areas.contains(batalha, 39.6584548, -8.8256477)
    # Centroid of the hole ring: inside the outline but excluded.
    assert not scan_areas.contains(batalha, 39.6595469, -8.8326741)


def test_multipolygon_matches_any_part():
    geometry = {
        "type": "MultiPolygon",
        "coordinates": [
            square(39.60, -8.90, 39.61, -8.89)["coordinates"],
            square(39.70, -8.80, 39.71, -8.79)["coordinates"],
        ],
    }
    polygons = scan_areas.normalize_geometry(geometry)
    assert scan_areas.contains(polygons, 39.605, -8.895)
    assert scan_areas.contains(polygons, 39.705, -8.795)
    assert not scan_areas.contains(polygons, 39.66, -8.85)


def test_geojson_feature_strings_and_plain_coordinates_are_accepted():
    feature = json.dumps(geojson("PortoDeMos"))
    assert scan_areas.normalize_geometry(feature)
    assert scan_areas.normalize_geometry(square(39.0, -9.0, 39.1, -8.9))
    assert scan_areas.normalize_geometry(
        {"path": [[39.0, -9.0], [39.1, -9.0], [39.1, -8.9]]}
    )
    assert scan_areas.normalize_geometry(
        {"multipath": [[[39.0, -9.0], [39.1, -9.0], [39.1, -8.9]]]}
    )


# ---------------------------------------------------------------------------
# Classification


def test_moita_coordinates_fall_in_moita_when_active():
    scan_areas.install(
        [*TWO_AREAS, MOITA_ROW],
        {**TWO_FENCES, "moita": MOITA_FENCE},
    )
    assert scan_areas.area_for(*MOITA_POINT) == "moita"


def test_moita_coordinates_fall_in_no_area_when_inactive():
    # The point is west of Leiria but nowhere near Marinha's real fence: it is
    # skipped, never guessed into the neighbouring area.
    scan_areas.install(TWO_AREAS, TWO_FENCES)
    assert scan_areas.area_for(*MOITA_POINT) is None


def test_real_leiria_and_marinha_points_are_classified():
    scan_areas.install(TWO_AREAS, TWO_FENCES)
    assert scan_areas.area_for(*LEIRIA_POINT) == "leiria"
    assert scan_areas.area_for(*MARINHA_POINT) == "marinha"
    assert scan_areas.area_for(38.0, -9.5) is None


def test_batalha_and_porto_de_mos_fixtures_classify_their_points():
    rows = [row("batalha", 3), row("portodemos", 4)]
    scan_areas.install(
        rows,
        {
            "batalha": geojson("Batalha"),
            "portodemos": geojson("PortoDeMos"),
        },
    )
    assert scan_areas.area_for(39.6330728, -8.8239954) == "batalha"
    assert scan_areas.area_for(39.5815922, -8.825309) == "portodemos"
    # The Batalha hole belongs to no area at all.
    assert scan_areas.area_for(39.6595469, -8.8326741) is None


def test_overlapping_fences_resolve_by_sort_order():
    overlap = square(39.70, -8.87, 39.80, -8.85)
    scan_areas.install(
        [row("leiria", 1), row("moita", 5)],
        {"leiria": overlap, "moita": overlap},
    )
    assert scan_areas.area_for(39.75, -8.86) == "leiria"


def test_inactive_rows_are_ignored_everywhere():
    scan_areas.install(
        [row("leiria", 1, active=0), row("marinha", 2)],
        {"leiria": TWO_FENCES["leiria"], "marinha": TWO_FENCES["marinha"]},
    )
    assert scan_areas.active_keys() == ["marinha"]
    assert scan_areas.area_for(*LEIRIA_POINT) is None
    assert scan_areas.label("leiria") == "Leiria"


# ---------------------------------------------------------------------------
# Registry-derived helpers


@pytest.mark.parametrize(
    "keys, text",
    [
        (["leiria"], "Leiria"),
        (["leiria", "marinha"], "Leiria e Marinha"),
        (["leiria", "marinha", "batalha"], "Leiria, Marinha e Batalha"),
    ],
)
def test_area_labels_in_a_sentence(keys, text):
    scan_areas.install(
        [row(key, n, label=key.title()) for n, key in enumerate(keys, 1)], {}
    )
    assert scan_areas.labels_text() == text


def test_area_labels_and_alert_roles_come_from_the_registry():
    scan_areas.install(
        [
            row("leiria", 1, label="Leiria", role="AlertasLeiria"),
            row("marinha", 2, active=0),
            row("batalha", 3, active=0, label="Batalha", role="AlertasBatalha"),
            row("portodemos", 4, active=0),
            row("moita", 5, active=0),
        ],
        {},
    )
    assert scan_areas.label("leiria") == "Leiria"
    assert scan_areas.label("nope") == "nope"
    assert scan_areas.short_label("leiria") == "Leiria"
    assert scan_areas.short_label("marinha") == "Marinha"
    assert scan_areas.short_label("nope") == "nope"
    assert scan_areas.labels() == "Leiria"
    assert scan_areas.alert_roles() == ["AlertasLeiria"]
    assert scan_areas.bit_for("leiria") == 1
    assert scan_areas.bit_for("batalha") == 4
    assert scan_areas.bit_for("portodemos") == 8
    assert scan_areas.bit_for("moita") == 16
    assert scan_areas.setting_code(["moita", "leiria"]) == 17
    assert scan_areas.color_for("marinha") == scan_areas.AREA_COLORS[1]


def test_bbox_is_the_union_of_the_active_fences():
    scan_areas.install(TWO_AREAS, TWO_FENCES)
    assert scan_areas.bbox() == (39.72, -8.99, 39.80, -8.75)
    assert scan_areas.area_bbox("leiria") == (39.72, -8.87, 39.80, -8.75)
    assert scan_areas.area_bbox("moita") is None


# ---------------------------------------------------------------------------
# Loading: registry, Dragonite API and the on-disk cache


def _rows():
    return [*TWO_AREAS, MOITA_ROW]


def _registry(rows):
    """Hand the module a fake poliswag handle whose registry read returns rows."""
    handle = FakeHandle()
    handle.cursor.fetchall.return_value = rows
    scan_areas.use(handle)
    return handle


async def test_refresh_reads_the_registry_and_dragonite_then_caches(
    monkeypatch, tmp_path
):
    _registry(_rows())
    monkeypatch.setattr(
        scan_areas.Config, "SCAN_AREA_CACHE", str(tmp_path / "areas.json")
    )

    async def fetch(rows, log=None):
        return {
            "leiria": TWO_FENCES["leiria"],
            "marinha": TWO_FENCES["marinha"],
            "moita": MOITA_FENCE,
        }

    monkeypatch.setattr(scan_areas, "_fetch_fences", fetch)
    assert await scan_areas.refresh() is True
    assert scan_areas.area_for(*MOITA_POINT) == "moita"

    payload = json.loads((tmp_path / "areas.json").read_text())
    assert set(payload["areas"]) == {"leiria", "marinha", "moita"}
    assert payload["areas"]["moita"]["dragonite_area"] == "moita"


async def test_dragonite_failure_falls_back_to_the_disk_cache(monkeypatch, tmp_path):
    _registry(_rows())
    cache = tmp_path / "areas.json"
    monkeypatch.setattr(scan_areas.Config, "SCAN_AREA_CACHE", str(cache))
    # A previous good fetch left the cache on disk.
    scan_areas._write_cache({"moita": MOITA_FENCE}, [MOITA_ROW])

    async def fail(rows, log=None):
        raise RuntimeError("Dragonite is restarting")

    monkeypatch.setattr(scan_areas, "_fetch_fences", fail)
    assert await scan_areas.refresh() is True
    assert scan_areas.area_for(*MOITA_POINT) == "moita"
    # Without a cached fence an active area is simply unknown, never guessed.
    assert scan_areas.area_for(*LEIRIA_POINT) is None


async def test_dragonite_failure_without_a_cache_keeps_classification_empty(
    monkeypatch, tmp_path
):
    _registry(_rows())
    monkeypatch.setattr(scan_areas.Config, "SCAN_AREA_CACHE", str(tmp_path / "no.json"))

    async def fail(rows, log=None):
        raise RuntimeError("Dragonite is down")

    monkeypatch.setattr(scan_areas, "_fetch_fences", fail)
    await scan_areas.refresh()
    assert scan_areas.active_keys() == ["leiria", "marinha", "moita"]
    assert scan_areas.area_for(*MOITA_POINT) is None


async def test_registry_read_failure_keeps_the_previous_snapshot(monkeypatch):
    scan_areas.install(TWO_AREAS, TWO_FENCES)

    _registry(_rows()).cursor.execute.side_effect = RuntimeError("db down")
    assert await scan_areas.refresh() is False
    assert scan_areas.area_for(*LEIRIA_POINT) == "leiria"


async def test_the_registry_is_one_unit_on_the_given_handle(monkeypatch, tmp_path):
    monkeypatch.setattr(
        scan_areas.Config, "SCAN_AREA_CACHE", str(tmp_path / "areas.json")
    )

    async def fetch(rows, log=None):
        return {}

    monkeypatch.setattr(scan_areas, "_fetch_fences", fetch)
    handle = _registry(_rows())
    assert await scan_areas.refresh() is True
    # Same options as the old connect(DB_POLISWAG, dict_rows=True): dict rows,
    # a 5 s read timeout, no autocommit; all three are unit()'s defaults.
    assert handle.units == [
        (scan_areas._read_registry, (), {}),
        (scan_areas._read_dragonite_areas, (), {}),
    ]
    handle.cursor.execute.assert_any_call(scan_areas._REGISTRY_SQL)
    handle.cursor.execute.assert_any_call(scan_areas._DRAGONITE_SQL)
    assert scan_areas.active_keys() == ["leiria", "marinha", "moita"]


async def test_without_a_handle_refresh_fails_like_a_failed_read():
    scan_areas.install(TWO_AREAS, TWO_FENCES)
    scan_areas.use(None)
    log = MagicMock()
    assert await scan_areas.refresh(log) is False
    message, level = log.call_args.args
    assert message.startswith("scan_area registry read failed:")
    assert level == "ERROR"
    # The previous snapshot is kept.
    assert scan_areas.area_for(*LEIRIA_POINT) == "leiria"


def test_reset_drops_the_handle_but_install_keeps_it():
    handle = FakeHandle()
    scan_areas.use(handle)
    scan_areas.install(TWO_AREAS, TWO_FENCES)
    assert scan_areas._db is handle
    scan_areas.reset()
    assert scan_areas._db is None


async def test_dragonite_listing_and_detail_are_parsed(monkeypatch):
    leiria = {**row("leiria", 1), "dragonite_area": "Leiria"}
    marinha = {**row("marinha", 2), "dragonite_area": "MarinhaGrande"}
    rows = [leiria, marinha]

    async def fetch_json(session, url):
        if url.endswith("/v2/areas/"):
            return {
                "areas": [
                    {"id": 9, "name": "Leiria"},
                    {"id": 10, "name": "MarinhaGrande"},
                ]
            }
        if url.endswith("/v2/areas/9"):
            return {"id": 9, "name": "Leiria", "geometry": TWO_FENCES["leiria"]}
        return {"id": 10, "name": "MarinhaGrande", "geometry": TWO_FENCES["marinha"]}

    monkeypatch.setattr(scan_areas, "_fetch_json", fetch_json)
    monkeypatch.setattr(scan_areas, "_session", lambda: MagicMock())
    monkeypatch.setattr(
        scan_areas.Config, "DRAGONITE_API_URL", "http://dragonite.test:7272"
    )
    fences = await scan_areas._fetch_fences(rows)
    assert set(fences) == {"leiria", "marinha"}
    assert scan_areas.normalize_geometry(fences["leiria"])


async def test_ensure_refreshes_at_most_every_ten_minutes(monkeypatch, tmp_path):
    calls = []

    _registry(_rows())
    monkeypatch.setattr(
        scan_areas.Config, "SCAN_AREA_CACHE", str(tmp_path / "areas.json")
    )

    async def fetch(rows, log=None):
        calls.append(1)
        return {"moita": MOITA_FENCE}

    monkeypatch.setattr(scan_areas, "_fetch_fences", fetch)
    assert await scan_areas.ensure() is True
    assert await scan_areas.ensure() is True
    assert calls == [1]
    # Push the snapshot past its window: the next ensure refreshes again.
    scan_areas._loaded_at -= scan_areas.REFRESH_SECONDS + 1
    scan_areas._last_attempt -= scan_areas.REFRESH_SECONDS + 1
    assert await scan_areas.ensure() is True
    assert calls == [1, 1]


def _stored(key, name, order, active=1, role=None):
    return {
        "area_key": key,
        "label": name,
        "dragonite_area": name,
        "poracle_area": key,
        "alert_role": role or f"Alertas{name}",
        "sort_order": order,
        "active": active,
    }


def test_dragonite_decides_which_areas_are_active():
    stored = [_stored("leiria", "Leiria", 1), _stored("moita", "Moita", 2, active=0)]
    live = [
        {"name": "Leiria", "enabled": False},
        {"name": "Moita", "enabled": True},
    ]
    merged = {
        row["area_key"]: row["active"]
        for row in scan_areas.merge_registry(stored, live)
    }
    assert merged == {"leiria": 0, "moita": 1}


def test_an_enabled_dragonite_area_without_a_row_gets_defaults():
    stored = [_stored("marinha", "MarinhaGrande", 2, role="AlertasMarinha")]
    live = [
        {"name": "MarinhaGrande", "enabled": True},
        {"name": "Maceira", "enabled": True},
        {"name": "PortoDeMos", "enabled": True},
        {"name": "Off", "enabled": False},
    ]
    rows = scan_areas.merge_registry(stored, live)
    assert [row["area_key"] for row in rows] == ["marinha", "maceira", "portodemos"]
    maceira = rows[1]
    assert maceira == {
        "area_key": "maceira",
        "label": "Maceira",
        "dragonite_area": "Maceira",
        "poracle_area": "maceira",
        "alert_role": "AlertasMaceira",
        "sort_order": 3,
        "active": 1,
    }
    assert rows[2]["label"] == "Porto De Mos"
    # The stored row keeps its own role and label.
    assert rows[0]["alert_role"] == "AlertasMarinha"


def test_unreadable_dragonite_leaves_the_registry_alone():
    stored = [_stored("leiria", "Leiria", 1, active=1)]
    assert scan_areas.merge_registry(stored, None) is stored


def test_a_dragonite_name_matches_its_row_ignoring_case():
    stored = [_stored("leiria", "Leiria", 1, active=0)]
    rows = scan_areas.merge_registry(stored, [{"name": "leiria", "enabled": True}])
    assert [(row["area_key"], row["active"]) for row in rows] == [("leiria", 1)]


# ---------------------------------------------------------------------------
# One bad area, and the bounding-box reject


async def test_one_bad_area_does_not_hold_back_the_other_fences(monkeypatch, tmp_path):
    cache = tmp_path / "areas.json"
    monkeypatch.setattr(scan_areas.Config, "SCAN_AREA_CACHE", str(cache))
    _registry([*TWO_AREAS, MOITA_ROW])
    # Moita has a good cached fence; Marinha has none anywhere.
    scan_areas._write_cache({"moita": MOITA_FENCE}, [MOITA_ROW])

    async def fetch_json(session, url):
        if url.endswith("/v2/areas/"):
            return [{"id": 1, "name": "leiria"}, {"id": 2, "name": "marinha"}]
        if url.endswith("/v2/areas/1"):
            return {"geometry": TWO_FENCES["leiria"]}
        return {"geofence": None}

    monkeypatch.setattr(scan_areas, "_fetch_json", fetch_json)
    monkeypatch.setattr(scan_areas, "_session", lambda: MagicMock())
    log = MagicMock()
    assert await scan_areas.refresh(log) is True

    assert scan_areas.area_for(*LEIRIA_POINT) == "leiria"
    assert scan_areas.area_for(*MOITA_POINT) == "moita"
    assert scan_areas.area_bbox("marinha") is None
    assert set(json.loads(cache.read_text())["areas"]) == {"leiria", "moita"}
    messages = [call.args[0] for call in log.call_args_list]
    assert any("'marinha' has no usable geofence" in m for m in messages)
    assert any("'moita' is not in /v2/areas/" in m for m in messages)


def test_bounding_box_reject_gives_the_same_answer_on_the_boundaries():
    fences = {
        "leiria": TWO_FENCES["leiria"],
        "marinha": geojson("Batalha"),
        "moita": MOITA_FENCE,
        # A slanted outline, so edges do not follow the box.
        "slant": {"path": [[39.1, -9.3], [39.2000001, -9.1], [39.3, -9.2999999]]},
    }
    rows = [row(key, order) for order, key in enumerate(fences, start=1)]
    scan_areas.install(rows, fences)
    loaded = scan_areas.fences()

    def plain(lat, lon):
        return next(
            (k for k in fences if scan_areas.contains(loaded[k], lat, lon)), None
        )

    points = []
    for polygons in loaded.values():
        for polygon in polygons:
            for ring in polygon:
                for (ay, ax), (by, bx) in zip(ring, ring[1:]):
                    points += [(ay, ax), ((ay + by) / 2, (ax + bx) / 2)]
        lat_min, lon_min, lat_max, lon_max = scan_areas.area_bbox(
            next(k for k, v in loaded.items() if v is polygons)
        )
        for lat in (lat_min, (lat_min + lat_max) / 2, lat_max):
            for lon in (lon_min, (lon_min + lon_max) / 2, lon_max):
                points.append((lat, lon))
    offsets = (0.0, 1e-13, -1e-13, 1e-9, -1e-9, 2e-9, -2e-9, 1e-6, -1e-6)
    checked = 0
    for lat, lon in points:
        for dlat in offsets:
            for dlon in offsets:
                assert scan_areas.area_for(lat + dlat, lon + dlon) == plain(
                    lat + dlat, lon + dlon
                )
                checked += 1
    assert checked > 1000
    assert scan_areas.area_for(float("nan"), -8.8) is None
