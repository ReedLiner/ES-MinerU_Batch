import json
import sys
import threading

import pytest

from app.core import config


@pytest.fixture()
def cfg_path(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(config, "CONFIG_PATH", path)
    return path


def test_roundtrip(cfg_path):
    config.save_key("  sk-test-123  ")
    assert config.load_key() == "sk-test-123"


def test_skip_existing_defaults_on_and_roundtrips(cfg_path):
    """默认必须跳过已转过的文件：2026-10-06 实测用户重拖同一文件夹，
    把已经付过的 714 页额度又付了一遍。开关要能关（想强制重转时）。"""
    assert config.load_settings()["skip_existing"] is True
    config.save_settings({**config.DEFAULT_SETTINGS, "skip_existing": False})
    assert config.load_settings()["skip_existing"] is False
    config.save_settings({**config.DEFAULT_SETTINGS, "skip_existing": True})
    assert config.load_settings()["skip_existing"] is True


def test_skip_existing_rejects_non_bool(cfg_path):
    with pytest.raises(ValueError):
        config.save_settings({**config.DEFAULT_SETTINGS, "skip_existing": "yes"})


def test_load_key_missing(cfg_path):
    assert config.load_key() is None


def test_load_key_bad_json(cfg_path):
    cfg_path.write_text("{not json", encoding="utf-8")
    assert config.load_key() is None


def test_save_key_rejects_empty(cfg_path):
    with pytest.raises(ValueError):
        config.save_key("   ")
    assert not cfg_path.exists()


def test_key_roundtrip_and_not_in_plain_text(cfg_path):
    config.save_key("sk-super-secret")
    assert config.load_key() == "sk-super-secret"
    raw = cfg_path.read_text(encoding="utf-8")
    if config._dpapi_protect(b"probe") is not None:  # 本机支持加密时才校验
        assert "sk-super-secret" not in raw


def test_legacy_plain_key_still_readable(cfg_path):
    cfg_path.write_text(json.dumps({"api_key": "sk-legacy"}), encoding="utf-8")
    assert config.load_key() == "sk-legacy"


def test_key_falls_back_to_plain_when_unavailable(cfg_path, monkeypatch):
    monkeypatch.setattr(config, "_dpapi_protect", lambda _b: None)
    if sys.platform == "win32":
        # Windows 上不允许静默明文落盘（H6）
        with pytest.raises(RuntimeError):
            config.save_key("sk-plain")
        assert not cfg_path.exists()
    else:
        config.save_key("sk-plain")
        assert config.load_key() == "sk-plain"


def test_clear_key(cfg_path):
    config.save_key("sk-abc")
    config.clear_key()
    assert config.load_key() is None


def test_clear_key_keeps_settings(cfg_path):
    config.save_settings({"is_ocr": True, "language": "en"})
    config.save_key("sk-abc")
    config.clear_key()
    assert config.load_key() is None
    assert config.load_settings()["is_ocr"] is True
    assert config.load_settings()["language"] == "en"


def test_concurrent_saves_keep_key(cfg_path):
    """C1：两个线程并发保存设置，Key 不得丢失。"""
    config.save_key("sk-keep-me")
    config.save_settings({"output_dir": ""})

    def writer(tag: str) -> None:
        for i in range(60):
            config.save_settings({"output_dir": f"{tag}-{i}"})

    t1 = threading.Thread(target=writer, args=("A",))
    t2 = threading.Thread(target=writer, args=("B",))
    t1.start(); t2.start(); t1.join(); t2.join()

    raw = cfg_path.read_text(encoding="utf-8")
    data = json.loads(raw)  # 完整可解析
    assert config.load_key() == "sk-keep-me"
    assert data[config.SETTINGS_FIELD]["output_dir"].startswith(("A-", "B-"))


def test_corrupt_config_quarantined_and_restored(cfg_path):
    """C1：损坏配置被隔离，并从备份恢复 Key。"""
    config.save_key("sk-abc")            # 写入 + 生成 .bak
    cfg_path.write_text("{not json", encoding="utf-8")
    assert config.load_key() == "sk-abc"  # 从备份恢复
    quarantined = list(cfg_path.parent.glob("config.json.corrupt-*"))
    assert quararantine_exists(quarantined)


def quararantine_exists(items) -> bool:
    return len(items) >= 1


def test_restored_config_is_persisted_at_once(cfg_path):
    """从备份恢复必须立刻落盘：否则下一次读又退回默认值（输出目录悄悄变回源文件旁），
    而任何一次保存都会用「只有设置、没有 Key」的内容覆盖掉唯一的备份。"""
    config.save_key("sk-abc")
    config.save_settings({**config.DEFAULT_SETTINGS, "output_dir": "D:/out"})
    cfg_path.write_text("{not json", encoding="utf-8")

    assert config.load_key() == "sk-abc"          # 第一次读：从备份恢复
    assert config.load_key() == "sk-abc"          # 之后每一次读都要还在
    assert config.load_settings()["output_dir"] == "D:/out"

    config.save_settings({**config.DEFAULT_SETTINGS, "batch_size": 3})
    assert config.load_key() == "sk-abc"          # 保存设置不能把 Key 挤掉


def test_plain_key_auto_migrates(cfg_path):
    """H6：读到明文 Key 自动升级为加密存储。"""
    cfg_path.write_text(json.dumps({"api_key": "sk-legacy-plain"}), encoding="utf-8")
    assert config.load_key() == "sk-legacy-plain"
    raw = cfg_path.read_text(encoding="utf-8")
    if config._dpapi_protect(b"x") is not None:
        assert "sk-legacy-plain" not in raw
        assert config.KEY_ENC_FIELD in raw


def test_masked():
    assert config.masked("sk-abcdefghij") == "sk-****"
    assert config.masked("abcd") == "****"
    assert config.masked("") == "****"


def test_config_path_under_appdata():
    assert config.CONFIG_PATH.name == "config.json"
    assert config.CONFIG_PATH.parent.name == "MinerUBatch"


def test_settings_default(cfg_path):
    assert config.load_settings() == config.DEFAULT_SETTINGS


def test_settings_roundtrip_keeps_key(cfg_path):
    config.save_key("sk-abc")
    config.save_settings({
        "is_ocr": True,
        "language": "japan",
        "output_dir": "D:/out",
        "rename_duplicates": True,
        "batch_size": 10,
        "auto_open": False,
    })
    assert config.load_key() == "sk-abc"
    s = config.load_settings()
    assert s["is_ocr"] is True
    assert s["language"] == "japan"
    assert s["output_dir"] == "D:/out"
    assert s["rename_duplicates"] is True
    assert s["batch_size"] == 10
    assert s["auto_open"] is False


def test_save_key_preserves_settings(cfg_path):
    config.save_settings({"is_ocr": True, "language": "en"})
    config.save_key("sk-abc")
    assert config.load_key() == "sk-abc"
    assert config.load_settings()["is_ocr"] is True
    assert config.load_settings()["language"] == "en"


def test_settings_rejects_bad_language(cfg_path):
    with pytest.raises(ValueError):
        config.save_settings({"is_ocr": False, "language": "xx"})
    assert config.load_settings()["language"] == "ch"


def test_settings_rejects_bad_batch_size(cfg_path):
    for bad in (0, 51, "10", 2.5):
        with pytest.raises(ValueError):
            config.save_settings({"batch_size": bad})
    assert config.load_settings()["batch_size"] == config.DEFAULT_SETTINGS["batch_size"]


def test_settings_bad_json_falls_back(cfg_path):
    cfg_path.write_text("{not json", encoding="utf-8")
    assert config.load_settings() == config.DEFAULT_SETTINGS


def test_settings_garbage_values_fall_back(cfg_path):
    cfg_path.write_text(
        json.dumps({"settings": {"is_ocr": "yes", "language": 42, "batch_size": 999}}),
        encoding="utf-8",
    )
    assert config.load_settings() == config.DEFAULT_SETTINGS


def test_language_options_cover_server_variants():
    """官方 language 取值表比界面现有 8 项更长；这几个对中文用户最实用。"""
    for code in ("ch_server", "east_slavic", "el", "th"):
        assert code in config.LANGUAGES, code


def test_ch_server_language_round_trips(cfg_path):
    config.save_settings({**config.DEFAULT_SETTINGS, "language": "ch_server"})
    assert config.load_settings()["language"] == "ch_server"


def test_extra_formats_menu_matches_verified_zip_names():
    assert set(config.EXTRA_FORMATS) == {"docx", "html", "latex"}


def test_extra_formats_defaults_to_off(cfg_path):
    assert config.DEFAULT_SETTINGS["extra_formats"] == []
    assert config.load_settings()["extra_formats"] == []


def test_extra_formats_round_trip_is_stable(cfg_path):
    config.save_settings({**config.DEFAULT_SETTINGS, "extra_formats": ["latex", "docx"]})
    assert config.load_settings()["extra_formats"] == ["docx", "latex"]


def test_extra_formats_rejects_unknown_format(cfg_path):
    with pytest.raises(ValueError):
        config.save_settings({**config.DEFAULT_SETTINGS, "extra_formats": ["exe"]})


def test_extra_formats_garbage_falls_back(cfg_path):
    cfg_path.write_text(json.dumps({"settings": {"extra_formats": "docx"}}), encoding="utf-8")
    assert config.load_settings()["extra_formats"] == []


def test_non_utf8_config_does_not_crash(cfg_path):
    """PowerShell 5.1 的 Out-File 默认写 UTF-16。以前 UnicodeDecodeError 会绕过
    损坏隔离逻辑，让程序启动即崩，界面都出不来。"""
    cfg_path.write_bytes('{"settings": {"is_ocr": true}}'.encode("utf-16"))
    assert config.load_settings() == config.DEFAULT_SETTINGS
    assert config.load_key() is None
