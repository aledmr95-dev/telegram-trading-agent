import pytest

from agent.secrets_store import SecretsError, TelegramSecrets, get_secrets, load, save, validate

TOKEN = "123456789:AAH" + "x" * 32


def fake_protect(b):
    return b"enc:" + b[::-1]


def fake_unprotect(b):
    assert b.startswith(b"enc:")
    return b[4:][::-1]


def test_env_wins(tmp_path):
    s = get_secrets(tmp_path / "s.bin", env={"TELEGRAM_TOKEN": TOKEN, "TELEGRAM_OWNER_ID": "42"})
    assert s == TelegramSecrets(TOKEN, 42)


def test_first_run_asks_saves_encrypted_then_reuses(tmp_path):
    path = tmp_path / "secrets" / "telegram.bin"
    answers = iter(["42"])
    s = get_secrets(path, env={}, ask=lambda _: next(answers), ask_secret=lambda _: TOKEN,
                    protect=fake_protect, unprotect=fake_unprotect, interactive=True)
    assert s.owner_id == 42
    assert TOKEN.encode() not in path.read_bytes()  # mai in chiaro su disco
    again = get_secrets(path, env={}, ask=lambda _: pytest.fail("non deve richiedere"),
                        ask_secret=lambda _: pytest.fail("non deve richiedere"),
                        protect=fake_protect, unprotect=fake_unprotect)
    assert again == s


def test_retries_on_bad_input(tmp_path):
    tokens = iter(["sbagliato", TOKEN])
    ids = iter(["abc", "42"])
    s = get_secrets(tmp_path / "s.bin", env={}, ask=lambda _: next(ids), ask_secret=lambda _: next(tokens),
                    protect=fake_protect, unprotect=fake_unprotect, interactive=True)
    assert s.owner_id == 42


def test_non_interactive_without_file_fails(tmp_path):
    with pytest.raises(SecretsError):
        get_secrets(tmp_path / "s.bin", env={}, protect=fake_protect, unprotect=fake_unprotect,
                    interactive=False)


def test_corrupted_file(tmp_path):
    path = tmp_path / "s.bin"
    path.write_bytes(b"garbage")
    with pytest.raises(SecretsError):
        load(path, fake_unprotect)


@pytest.mark.parametrize("token,oid", [("abc", "1"), (TOKEN, "x"), (TOKEN, "-5")])
def test_validate(token, oid):
    with pytest.raises(SecretsError):
        validate(token, oid)


def test_save_load_roundtrip(tmp_path):
    s = TelegramSecrets(TOKEN, 7)
    save(s, tmp_path / "a" / "b.bin", fake_protect)
    assert load(tmp_path / "a" / "b.bin", fake_unprotect) == s
