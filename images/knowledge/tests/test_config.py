"""The environment contract: every gate defaults off and bad values fail closed."""
import pytest

from knowledge.config import ConfigError, Settings

TOKEN = "T" * 32


def test_empty_environment_is_fully_off():
    settings = Settings.from_env({})
    assert settings.sources == ()
    assert settings.zdr_verified is False
    assert settings.token is None


def test_sources_keep_their_order():
    settings = Settings.from_env({"KNOWLEDGE_SOURCES": "vikunja,outline"})
    assert settings.sources == ("vikunja", "outline")


def test_all_four_sources_can_be_enabled():
    value = "outline,paperless,karakeep,vikunja"
    assert Settings.from_env({"KNOWLEDGE_SOURCES": value}).sources == tuple(value.split(","))


@pytest.mark.parametrize("value", [
    "outline,outline", "outline,,paperless", ",outline", "outline,", "outline, paperless",
    " outline", "Outline", "telegram", "outline;paperless", "outline,paperless,karakeep,vikunja,outline",
    "\u043eutline",
])
def test_malformed_unknown_or_duplicate_sources_are_rejected(value):
    with pytest.raises(ConfigError) as caught:
        Settings.from_env({"KNOWLEDGE_SOURCES": value})
    assert "KNOWLEDGE_SOURCES" in str(caught.value)


def test_a_rejected_value_is_never_echoed():
    with pytest.raises(ConfigError) as caught:
        Settings.from_env({"KNOWLEDGE_SOURCES": "canary-value-123"})
    assert "canary" not in str(caught.value)


@pytest.mark.parametrize(("value", "verified"), [
    ("true", True), ("True", False), ("TRUE", False), ("1", False), ("yes", False), (" true", False),
    ("true ", False), ("", False), ("false", False),
])
def test_zdr_attestation_is_the_exact_word_true(value, verified):
    assert Settings.from_env({"KNOWLEDGE_ZDR_VERIFIED": value}).zdr_verified is verified


def test_a_valid_token_is_kept():
    assert Settings.from_env({"KNOWLEDGE_TOKEN": TOKEN}).token == TOKEN


def test_an_empty_token_means_no_token():
    assert Settings.from_env({"KNOWLEDGE_TOKEN": ""}).token is None


@pytest.mark.parametrize("value", ["T" * 31, "T" * 31 + "-", "T" * 31 + " ", "T" * 31 + "\u0414", " " + "T" * 32])
def test_short_or_non_alphanumeric_tokens_are_rejected_without_echo(value):
    with pytest.raises(ConfigError) as caught:
        Settings.from_env({"KNOWLEDGE_TOKEN": value})
    assert "KNOWLEDGE_TOKEN" in str(caught.value)
    assert "TTTT" not in str(caught.value)


def test_settings_repr_never_shows_the_token():
    settings = Settings.from_env({"KNOWLEDGE_TOKEN": TOKEN})
    assert TOKEN not in repr(settings)
    assert TOKEN not in str(settings)
