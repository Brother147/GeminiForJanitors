import pytest
from cryptography.fernet import Fernet, MultiFernet

import gfjproxy.keyring_crypto as keyring_crypto


def test_keyring_values_are_authenticated_and_round_trip(monkeypatch):
    cipher = MultiFernet([Fernet(Fernet.generate_key())])
    monkeypatch.setattr(keyring_crypto, "_cipher", cipher)

    encrypted = keyring_crypto.encrypt_keyring_value('{"refresh_token":"secret"}')

    assert encrypted.startswith("enc:v1:")
    assert keyring_crypto.decrypt_keyring_value(encrypted) == '{"refresh_token":"secret"}'
    assert "secret" not in encrypted


def test_keyring_rejects_legacy_plaintext(monkeypatch):
    cipher = MultiFernet([Fernet(Fernet.generate_key())])
    monkeypatch.setattr(keyring_crypto, "_cipher", cipher)

    with pytest.raises(ValueError, match="Unencrypted legacy"):
        keyring_crypto.decrypt_keyring_value('{"refresh_token":"plaintext"}')


def test_keyring_rotation_can_decrypt_old_values(monkeypatch):
    old_key = Fernet.generate_key()
    new_key = Fernet.generate_key()
    old_cipher = Fernet(old_key)
    old_value = "enc:v1:" + old_cipher.encrypt(b"old credential").decode("ascii")
    monkeypatch.setattr(
        keyring_crypto,
        "_cipher",
        MultiFernet([Fernet(new_key), Fernet(old_key)]),
    )

    assert keyring_crypto.decrypt_keyring_value(old_value) == "old credential"
    assert keyring_crypto.encrypt_keyring_value("new credential") != old_value
