import json

import pytest

from microplaite_ui.services.preferences import PreferencesStore, UserPreferences


def test_preferences_store_saves_and_loads_json(tmp_path) -> None:
    path = tmp_path / "settings.json"
    store = PreferencesStore(path)

    store.save(
        UserPreferences(
            target_c=42.25,
            pump_target_rpm=-9.8,
            neopixel_enabled=False,
            neopixel_brightness_percent=35,
            timelapse_storage_mode="external",
            timelapse_interval_value=3,
            timelapse_interval_unit="minutes",
            timelapse_brightness_percent=44,
            timelapse_led_stabilization_ms=3200,
            timelapse_total_duration_min=90,
            timelapse_infinite=True,
            live_record_video=True,
            video_storage_mode="external",
        )
    )

    raw = json.loads(path.read_text(encoding="utf-8"))
    loaded = store.load()

    assert raw["target_c"] == 42.25
    assert loaded.target_c == 42.25
    assert loaded.pump_target_rpm == -9.8
    assert loaded.neopixel_enabled is False
    assert loaded.timelapse_storage_mode == "external"
    assert loaded.timelapse_interval_unit == "minutes"
    assert loaded.timelapse_led_stabilization_ms == 3200
    assert loaded.timelapse_infinite is True
    assert loaded.live_record_video is True
    assert loaded.video_storage_mode == "external"


@pytest.mark.parametrize("value", ["null", "true", "NaN", "Infinity"])
def test_preferences_use_default_for_unusable_temperature_target(tmp_path, value) -> None:
    path = tmp_path / "settings.json"
    path.write_text(f'{{"target_c": {value}}}', encoding="utf-8")

    assert PreferencesStore(path).load().target_c == 41.0


@pytest.mark.parametrize("saved", [0, 19.99])
def test_saved_target_below_the_esp32_minimum_is_raised_to_it(tmp_path, saved) -> None:
    """Not to the 41 °C default: an old low setpoint must never become a hot one."""
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"target_c": saved}), encoding="utf-8")

    assert PreferencesStore(path).load().target_c == 20.0


def test_preferences_store_validates_bad_values(tmp_path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "target_c": 999,
                "pump_target_rpm": -100.1,
                "neopixel_brightness_percent": 500,
                "timelapse_storage_mode": "bad",
                "timelapse_interval_value": 0,
                "timelapse_interval_unit": "hours",
                "timelapse_led_stabilization_ms": 999999,
                "timelapse_total_duration_min": -1,
                "live_record_video": 1,
                "video_storage_mode": "bad",
            }
        ),
        encoding="utf-8",
    )

    prefs = PreferencesStore(path).load()

    assert prefs.target_c == 60.0
    assert prefs.pump_target_rpm == 0.0
    assert prefs.neopixel_brightness_percent == 100
    assert prefs.timelapse_storage_mode == "internal"
    assert prefs.timelapse_interval_value == 1
    assert prefs.timelapse_interval_unit == "seconds"
    assert prefs.timelapse_led_stabilization_ms == 60000
    assert prefs.timelapse_total_duration_min == 1
    assert prefs.live_record_video is True
    assert prefs.video_storage_mode == "internal"


def test_preferences_normalize_signed_pump_target(tmp_path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"pump_target_rpm": -0.14}', encoding="utf-8")

    prefs = PreferencesStore(path).load()

    assert prefs.pump_target_rpm == -0.1


def test_preferences_use_safe_zero_for_non_finite_pump_target(tmp_path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"pump_target_rpm": NaN}', encoding="utf-8")

    prefs = PreferencesStore(path).load()

    assert prefs.pump_target_rpm == 0.0


def test_preferences_use_safe_zero_for_invalid_pump_target_type(tmp_path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"pump_target_rpm": "-10"}', encoding="utf-8")

    prefs = PreferencesStore(path).load()

    assert prefs.pump_target_rpm == 0.0


def test_preferences_save_normalizes_invalid_pump_target_to_safe_zero(tmp_path) -> None:
    path = tmp_path / "settings.json"
    store = PreferencesStore(path)

    store.save(UserPreferences(pump_target_rpm=float("inf")))

    assert json.loads(path.read_text(encoding="utf-8"))["pump_target_rpm"] == 0.0
    assert store.load().pump_target_rpm == 0.0


def test_timelapse_stabilization_uses_new_2500_ms_default_for_legacy_preferences(
    tmp_path,
) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"timelapse_light_duration_s": 1.0}', encoding="utf-8")

    prefs = PreferencesStore(path).load()

    assert prefs.timelapse_led_stabilization_ms == 2500
