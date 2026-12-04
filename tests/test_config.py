import pytest

from tiktok_recorder.config import ConfigError, load_config


def write(tmp_path, text):
    p = tmp_path / "config.yaml"
    p.write_text(text)
    return p


def test_valid_config_and_env_override(tmp_path):
    p = write(tmp_path, "accounts:\n  - username: '@Alice_1'\n  - username: bob\n  - username: alice_1\ntelegram:\n  chat_id: YOUR_TELEGRAM_CHAT_ID\n")
    cfg = load_config(p, env={"TELEGRAM_CHAT_ID": "-100123"})
    assert cfg.accounts == ("alice_1", "bob")
    assert cfg.telegram.chat_id == "-100123"
    assert cfg.recording.format == "mp4"


def test_placeholder_chat_id_is_empty(tmp_path):
    cfg = load_config(write(tmp_path, "accounts: [x1]\ntelegram: {chat_id: YOUR_TELEGRAM_CHAT_ID}\n"), env={})
    assert cfg.telegram.chat_id == ""


@pytest.mark.parametrize("bad", ["accounts: []", "accounts: ['a b']", "accounts: [x1]\nrecording: {format: avi}",
                                 "accounts: [x1]\nrecording: {max_runtime: 99999}", "accounts: [x1]\ntelegram: {mode: smoke}"])
def test_invalid_configs(tmp_path, bad):
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, bad), env={})
