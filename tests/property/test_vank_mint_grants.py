"""Grant history across a key rotation, and `vank grant sign` with an external authority key."""
from __future__ import annotations

import base64
import json
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from vank import cli
from vank.core import (
    MintAuthority,
    MintEvent,
    MintGrant,
    MintNode,
    load_state,
    save_state,
    unit_key,
    verify_report,
)
from vank.crypto import content_hash, generate_keypair, sign_payload
from vank.trust import ENV_VAR, did_key_from_public_key


def _did(authority: MintAuthority) -> str:
    return did_key_from_public_key(authority.keypair.public_key)


def _grant(authority: MintAuthority, node: MintNode) -> MintGrant:
    return authority.issue_grant(producer_public_key=node.producer_public_key, kvk_number="1",
                                 xrf_lab_accreditation="L", sample_custody_ref="C",
                                 materials=["vanadium"])


@pytest.fixture
def clock(monkeypatch):
    """A controllable clock for grants, installs and events."""
    now = {"t": 1_800_000_000}
    monkeypatch.setattr("vank.core._now", lambda: now["t"])
    return now


# ------------------------------------------------------------- rotation
def test_events_keep_their_grant_after_rotation(clock):
    old, new = MintAuthority(generate_keypair()), MintAuthority(generate_keypair())
    node = MintNode(generate_keypair(), trusted_authorities=[_did(old), _did(new)])
    node.install_grant(_grant(old, node))
    node.measure(material="vanadium", batch_id="B1", mass_kg="10", grade_ppm=500000,
                 assay_id="A1")
    clock["t"] += 3600
    node.install_grant(_grant(new, node))
    clock["t"] += 60
    node.measure(material="vanadium", batch_id="B2", mass_kg="10", grade_ppm=500000,
                 assay_id="A2")

    assert [r.grant.authority_public_key for r in node.grant_history] == [
        old.keypair.public_key, new.keypair.public_key]
    assert node.grant.authority_public_key == new.keypair.public_key
    assert node.events[0].grant_id != node.events[1].grant_id
    audit = node.audit()
    assert audit["ok"], audit["errors"]
    assert audit["balance"] == 10000

    report = node.export_report()
    assert verify_report(report, [_did(old), _did(new)])["ok"]
    restored = MintNode(node.producer_keypair, events=node.events,
                        grant_history=node.grant_history,
                        trusted_authorities=[_did(old), _did(new)])
    assert restored.audit()["ok"]


def _late_event(node, grant, created_at):
    """A correctly signed mint event under ``grant``, built without the checks in ``measure``."""
    event = MintEvent(event_id="", event_type="assay_mint",
                      producer_public_key=node.producer_public_key, grant_id=grant.grant_id,
                      material="vanadium", batch_id="LATE", mass_g=1000, grade_ppm=1000,
                      assay_id="LATE", contained_ug=1_000_000,
                      tokens_delta=1_000_000 // grant.ug_per_token,
                      unit_key=unit_key(node.producer_public_key, "vanadium", "LATE"),
                      created_at=created_at, previous_event_id=None, signature="")
    return replace(event, event_id=content_hash(event.payload()),
                   signature=sign_payload(node.producer_keypair.private_key, event.payload()))


def test_superseded_grant_cannot_cover_later_events(clock):
    old, new = MintAuthority(generate_keypair()), MintAuthority(generate_keypair())
    node = MintNode(generate_keypair(), trusted_authorities=[_did(old), _did(new)])
    node.install_grant(_grant(old, node))
    old_grant = node.grant
    clock["t"] += 3600
    node.install_grant(_grant(new, node))
    # An event that claims the old grant after the new one became active.
    node.events.append(_late_event(node, old_grant, clock["t"] + 10))
    errors = node.audit()["errors"]
    assert "event[0]: grant was superseded before created_at" in errors


def test_removing_an_authority_fails_the_events_under_its_grants(clock):
    old, new = MintAuthority(generate_keypair()), MintAuthority(generate_keypair())
    node = MintNode(generate_keypair(), trusted_authorities=[_did(old), _did(new)])
    node.install_grant(_grant(old, node))
    node.measure(material="vanadium", batch_id="B1", mass_kg="10", grade_ppm=500000,
                 assay_id="A1")
    clock["t"] += 60
    node.install_grant(_grant(new, node))
    node.trusted_authorities = [_did(new)]
    assert "grant[0]: grant authority is not a trusted authority" in node.audit()["errors"]


def test_install_grant_rejects_older_or_superseded_grants(clock):
    old, new = MintAuthority(generate_keypair()), MintAuthority(generate_keypair())
    node = MintNode(generate_keypair(), trusted_authorities=[_did(old), _did(new)])
    first = _grant(old, node)
    clock["t"] += 60
    second = _grant(new, node)
    node.install_grant(second)
    with pytest.raises(ValueError, match="older than the active grant"):
        node.install_grant(first)
    node.install_grant(second)  # re-installing the active grant is a no-op
    assert len(node.grant_history) == 1


def test_grant_history_survives_a_state_round_trip(tmp_path, monkeypatch, clock):
    state_path = tmp_path / "node.json"
    state = load_state(state_path, demo_authority=False)
    old, new = MintAuthority(generate_keypair()), MintAuthority(generate_keypair())
    monkeypatch.setenv(ENV_VAR, f"{_did(old)},{_did(new)}")
    state.node.install_grant(_grant(old, state.node))
    state.node.measure(material="vanadium", batch_id="B1", mass_kg="1", grade_ppm=500000,
                       assay_id="A1")
    clock["t"] += 60
    state.node.install_grant(_grant(new, state.node))
    save_state(state, state_path)
    data = json.loads(state_path.read_text())
    assert len(data["grant_history"]) == 2 and data["grant"] == data["grant_history"][1]["grant"]
    loaded = load_state(state_path)
    assert loaded.node.grant_history == state.node.grant_history
    assert loaded.node.audit()["ok"]


def test_state_without_history_still_loads(tmp_path, monkeypatch):
    authority = MintAuthority(generate_keypair())
    monkeypatch.setenv(ENV_VAR, _did(authority))
    state_path = tmp_path / "node.json"
    state = load_state(state_path, demo_authority=False)
    state.node.install_grant(_grant(authority, state.node))
    data = state.to_dict()
    del data["grant_history"]                                  # a file from an older version
    state_path.write_text(json.dumps(data))
    loaded = load_state(state_path)
    assert loaded.node.grant == state.node.grant
    assert loaded.node.grant_history[0].valid_from == state.node.grant.issued_at


# ------------------------------------------------------------- vank grant sign
def _write_key(path, key, passphrase=None):
    encryption = (serialization.BestAvailableEncryption(passphrase) if passphrase
                  else serialization.NoEncryption())
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                       serialization.PrivateFormat.PKCS8, encryption))
    return path


def _sign_args(key_path, producer, out, *extra):
    return ["grant", "sign", "--key", str(key_path), "--producer", producer, "--kvk", "1",
            "--lab", "L", "--custody", "C", "--material", "vanadium", "--output", str(out), *extra]


def _authority_did(key):
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return did_key_from_public_key(base64.b64encode(raw).decode())


def test_grant_sign_with_encrypted_key_installs_on_the_node(tmp_path, monkeypatch, capsys):
    key = Ed25519PrivateKey.generate()
    passphrase = "synthetic test passphrase"
    key_path = _write_key(tmp_path / "root.pem", key, passphrase.encode())
    prompts = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: prompts.append(prompt) or passphrase)

    node = MintNode(generate_keypair(), trusted_authorities=[_authority_did(key)])
    out = tmp_path / "grant.json"
    cli.main(_sign_args(key_path, node.producer_public_key, out))
    printed = capsys.readouterr()
    assert prompts == [f"passphrase for {key_path}: "]
    assert passphrase not in printed.out + printed.err + out.read_text()
    result = json.loads(printed.out)
    assert result["ok"] and result["authority"] == _authority_did(key)

    grant = MintGrant.from_dict(json.loads(out.read_text()))
    node.install_grant(grant)
    node.measure(material="vanadium", batch_id="B1", mass_kg="10", grade_ppm=500000,
                 assay_id="A1")
    assert node.audit()["ok"] and node.balance() == 5000


def test_grant_sign_install_grant_end_to_end(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    key_path = _write_key(tmp_path / "root.pem", key, b"pw")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: "pw")
    monkeypatch.setenv(ENV_VAR, _authority_did(key))
    state_path = tmp_path / "node.json"
    save_state(load_state(state_path, demo_authority=False), state_path)
    producer = json.loads(state_path.read_text())["producer_public_key"]
    cli.main(_sign_args(key_path, producer, tmp_path / "grant.json"))
    cli.main(["--state", str(state_path), "install-grant", str(tmp_path / "grant.json")])
    assert load_state(state_path).node.grant is not None


def test_grant_sign_refuses_an_unencrypted_key_unless_asked(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    key_path = _write_key(tmp_path / "root.pem", key)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _p: pytest.fail("no prompt expected"))
    producer = generate_keypair().public_key
    with pytest.raises(SystemExit) as exc:
        cli.main(_sign_args(key_path, producer, tmp_path / "g.json"))
    assert "not encrypted" in str(exc.value.code) and "--insecure-unencrypted" in str(exc.value.code)
    assert not (tmp_path / "g.json").exists()
    cli.main(_sign_args(key_path, producer, tmp_path / "g.json", "--insecure-unencrypted"))
    assert MintGrant.from_dict(json.loads((tmp_path / "g.json").read_text())).verify()


def test_grant_sign_wrong_passphrase_and_wrong_key_type(tmp_path, monkeypatch):
    key_path = _write_key(tmp_path / "root.pem", Ed25519PrivateKey.generate(), b"right")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _p: "wrong")
    producer = generate_keypair().public_key
    with pytest.raises(SystemExit) as exc:
        cli.main(_sign_args(key_path, producer, tmp_path / "g.json"))
    assert exc.value.code == "error: cannot decrypt the key file (wrong passphrase?)"

    p256 = _write_key(tmp_path / "p256.pem", ec.generate_private_key(ec.SECP256R1()), b"right")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _p: "right")
    with pytest.raises(SystemExit) as exc:
        cli.main(_sign_args(p256, producer, tmp_path / "g.json"))
    assert exc.value.code.startswith("error: the key is an ECDSA key (secp256r1), not an Ed25519")


# OpenSSH key files, as written by `ssh-keygen -t ed25519` (bcrypt KDF when encrypted).
def _write_openssh_key(path, key, passphrase=None):
    encryption = (serialization.BestAvailableEncryption(passphrase) if passphrase
                  else serialization.NoEncryption())
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                       serialization.PrivateFormat.OpenSSH, encryption))
    return path


def test_grant_sign_accepts_an_encrypted_openssh_key(tmp_path, monkeypatch, capsys):
    key = Ed25519PrivateKey.generate()
    passphrase = "synthetic ssh passphrase"
    key_path = _write_openssh_key(tmp_path / "root_ed25519", key, passphrase.encode())
    assert key_path.read_bytes().startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----")
    prompts = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: prompts.append(prompt) or passphrase)

    node = MintNode(generate_keypair(), trusted_authorities=[_authority_did(key)])
    out = tmp_path / "grant.json"
    cli.main(_sign_args(key_path, node.producer_public_key, out))
    printed = capsys.readouterr()
    assert prompts == [f"passphrase for {key_path}: "]
    assert passphrase not in printed.out + printed.err + out.read_text()
    assert json.loads(printed.out)["authority"] == _authority_did(key)

    node.install_grant(MintGrant.from_dict(json.loads(out.read_text())))
    node.measure(material="vanadium", batch_id="B1", mass_kg="10", grade_ppm=500000,
                 assay_id="A1")
    assert node.audit()["ok"]


def test_grant_sign_openssh_key_rules_match_pem(tmp_path, monkeypatch):
    producer = generate_keypair().public_key
    plain = _write_openssh_key(tmp_path / "plain_ed25519", Ed25519PrivateKey.generate())
    monkeypatch.setattr(cli.getpass, "getpass", lambda _p: pytest.fail("no prompt expected"))
    with pytest.raises(SystemExit) as exc:
        cli.main(_sign_args(plain, producer, tmp_path / "g.json"))
    assert "not encrypted" in str(exc.value.code) and "--insecure-unencrypted" in str(exc.value.code)
    assert not (tmp_path / "g.json").exists()
    cli.main(_sign_args(plain, producer, tmp_path / "g.json", "--insecure-unencrypted"))
    assert MintGrant.from_dict(json.loads((tmp_path / "g.json").read_text())).verify()

    encrypted = _write_openssh_key(tmp_path / "enc_ed25519", Ed25519PrivateKey.generate(), b"right")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _p: "wrong")
    with pytest.raises(SystemExit) as exc:
        cli.main(_sign_args(encrypted, producer, tmp_path / "w.json"))
    assert exc.value.code == "error: cannot decrypt the key file (wrong passphrase?)"


@pytest.mark.parametrize("make_key, kind", [
    (lambda: ec.generate_private_key(ec.SECP256R1()), "an ECDSA key (secp256r1)"),
    (lambda: rsa.generate_private_key(public_exponent=65537, key_size=2048), "an RSA key"),
])
def test_grant_sign_refuses_a_non_ed25519_openssh_key(tmp_path, monkeypatch, make_key, kind):
    key_path = _write_openssh_key(tmp_path / "other_key", make_key(), b"pw")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _p: "pw")
    with pytest.raises(SystemExit) as exc:
        cli.main(_sign_args(key_path, generate_keypair().public_key, tmp_path / "g.json"))
    assert exc.value.code == (f"error: the key is {kind}, not an Ed25519 private key; "
                              "vank grant sign needs an Ed25519 key (for example ssh-keygen -t ed25519)")
    assert not (tmp_path / "g.json").exists()


def test_grant_sign_rejects_a_malformed_producer_key(tmp_path, monkeypatch):
    key_path = _write_key(tmp_path / "root.pem", Ed25519PrivateKey.generate())
    with pytest.raises(SystemExit) as exc:
        cli.main(_sign_args(key_path, "not-a-key", tmp_path / "g.json", "--insecure-unencrypted"))
    assert exc.value.code == "error: --producer must be a base64 Ed25519 public key (32 bytes)"
