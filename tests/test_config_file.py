import pytest

from downsort import config

# a made-up token in the right shape, built at runtime so secret scanners don't mistake it for a real one
FAKE_TOKEN = "1" * 9 + ":" + "x" * 35


def test_settings_file_and_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    for k in config.REQUIRED + ("TG_API_ID", "MOVIES_DIR"):
        monkeypatch.delenv(k, raising=False)
    assert config.missing_required() == list(config.REQUIRED)
    config.write_file(config.settings_path(), {
        "TG_API_ID": "1234567", "TG_API_HASH": "0123456789abcdef0123456789abcdef",
        "TG_BOT_TOKEN": FAKE_TOKEN, "ALLOWED_USERS": "111,222",
        "MOVIES_DIR": "/media/Movies", "TMDB_API_KEY": ""})
    assert config.missing_required() == []
    cfg = config.load()
    assert cfg.allowed_users == {111, 222} and cfg.movies_dir == "/media/Movies"
    monkeypatch.setenv("MOVIES_DIR", "/elsewhere")               # the environment wins
    assert config.load().movies_dir == "/elsewhere"
    with pytest.raises(config.ConfigError):
        config.load({"TG_BOT_TOKEN": "nope"})
