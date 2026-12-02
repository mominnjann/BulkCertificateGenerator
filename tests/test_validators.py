import pytest

from validators import (
    ValidationError, extract_command_argument, parse_names, sanitize_event_name,
    sanitize_filename, unique_filename, validate_description,
)


def test_comma_separated_parsing_and_trimming():
    assert parse_names("  Rahul Sharma ,Aisha   Khan,  Adil Ahmad ") == ["Rahul Sharma", "Aisha Khan", "Adil Ahmad"]


def test_single_name():
    assert parse_names("Rahul Sharma") == ["Rahul Sharma"]


@pytest.mark.parametrize("bad", ["", "   ", "A,,B", "A, ,B", "A,", ",A"])
def test_empty_names_rejected(bad):
    with pytest.raises(ValidationError):
        parse_names(bad)


def test_unicode_names_preserved():
    names = parse_names("José Núñez,Zoë Müller,محمد علي,राहुल शर्मा")
    assert names == ["José Núñez", "Zoë Müller", "محمد علي", "राहुल शर्मा"]
    assert sanitize_filename("राहुल शर्मा") == "राहुल शर्मा"


def test_limits():
    with pytest.raises(ValidationError):
        parse_names("A,B,C", max_names=2)
    with pytest.raises(ValidationError):
        parse_names("x" * 200, max_name_length=80)


def test_duplicate_filenames_get_suffix():
    used = set()
    assert [unique_filename("Rahul Sharma", used) for _ in range(3)] == [
        "Rahul Sharma.png", "Rahul Sharma_2.png", "Rahul Sharma_3.png"]


def test_duplicates_case_insensitive():
    used = set()
    assert unique_filename("rahul", used) == "rahul.png"
    assert unique_filename("Rahul", used) == "Rahul_2.png"


@pytest.mark.parametrize("evil", ["../../etc/passwd", "..\\..\\x", "/abs/path", "a/b", "CON", "name\x00x", "...", "<>:?*"])
def test_filename_is_single_safe_component(evil):
    out = sanitize_filename(evil)
    assert out and "/" not in out and "\\" not in out and ".." not in out and "\x00" not in out
    assert out.upper() != "CON"


def test_event_name():
    assert sanitize_event_name("EDS SBC") == "EDS_SBC"
    assert "/" not in sanitize_event_name("../EDS/SBC")
    with pytest.raises(ValidationError):
        sanitize_event_name("   ")


def test_description_validation_preserves_punctuation():
    d = "For participating in \"IEEE\" talk: SiC (power) devices & more!"
    assert validate_description(d) == d
    assert validate_description("  a  b\nc  ") == "a  b c"
    with pytest.raises(ValidationError):
        validate_description("   ")
    with pytest.raises(ValidationError):
        validate_description(None)
    with pytest.raises(ValidationError):
        validate_description("x" * 2000, max_length=1000)


def test_extract_command_argument():
    assert extract_command_argument("/set_name@MyBot  Rahul  Sharma ") == "Rahul  Sharma"
    assert extract_command_argument("/set_name") == ""


def test_telegram_bold_entities_to_markup():
    from types import SimpleNamespace as E
    from richtext import entities_to_markup, parse_markup
    text = "/set_description For the IEEE Talk 😀 on SiC"
    start = text.index("IEEE")
    ent = [E(type="bold", offset=len("/set_description For the "), length=len("IEEE Talk 😀") + 1)]
    out = entities_to_markup(text, ent)
    assert out == "/set_description For the **IEEE Talk 😀** on SiC"
    assert parse_markup(out)[0] == text


def test_config_is_single_user(monkeypatch, tmp_path):
    import pytest as _pt
    from config import Config, ConfigError
    env = tmp_path / "e"; env.write_text("")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:FAKE")
    monkeypatch.delenv("ADMIN_USER_IDS", raising=False)
    monkeypatch.setenv("OWNER_USER_ID", "42")
    assert Config.from_env(env).admin_ids == [42]
    monkeypatch.setenv("OWNER_USER_ID", "1,2")
    with _pt.raises(ConfigError):
        Config.from_env(env)
    monkeypatch.setenv("OWNER_USER_ID", "")
    with _pt.raises(ConfigError):
        Config.from_env(env)
