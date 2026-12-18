"""Explicit trust anchors for mint reports, and grant rules re-checked by the audit."""
from __future__ import annotations

import random
from dataclasses import replace

import pytest

from vank import cli
from vank.core import MintAuthority, MintEvent, MintNode, unit_key, verify_report
from vank.crypto import content_hash, generate_keypair, sign_payload
from vank.trust import (
    ENV_VAR,
    MINT_CLOSED_MESSAGE,
    TrustConfigError,
    _b58encode,
    did_key_from_public_key,
    public_key_from_did_key,
    resolve_trusted_authorities,
)


def _did(authority: MintAuthority) -> str:
    return did_key_from_public_key(authority.keypair.public_key)


def _registered(trusted=True, **grant_kw):
    authority = MintAuthority(generate_keypair())
    node = MintNode(generate_keypair(), trusted_authorities=[_did(authority)])
    node.register(authority, kvk_number="12345678", xrf_lab_accreditation="L001",
                  sample_custody_ref="C-1", materials=["vanadium"], **grant_kw)
    if not trusted:
        node.trusted_authorities = []
    return authority, node


def _event_signed_by(node, signer, **fields):
    """An assay_mint event built directly, bypassing the checks in ``measure``."""
    base = dict(event_type="assay_mint", producer_public_key=signer.public_key,
                grant_id=node.grant.grant_id, material="vanadium", batch_id="B",
                mass_g=1000, grade_ppm=1000, assay_id="A", contained_ug=0,
                tokens_delta=0, unit_key="", created_at=node.grant.issued_at,
                previous_event_id=None)
    base.update(fields)
    base["contained_ug"] = base["mass_g"] * base["grade_ppm"]
    base["tokens_delta"] = base["contained_ug"] // node.grant.ug_per_token
    if not base["unit_key"]:
        base["unit_key"] = unit_key(base["producer_public_key"], base["material"], base["batch_id"])
    event = MintEvent(event_id="", signature="", **base)
    return replace(event, event_id=content_hash(event.payload()),
                   signature=sign_payload(signer.private_key, event.payload()))


def _errors(node):
    audit = node.audit()
    assert not audit["ok"]
    return " | ".join(audit["errors"])


# ------------------------------------------------------------- trust anchor
def test_did_key_round_trip():
    kp = generate_keypair()
    did = did_key_from_public_key(kp.public_key)
    assert did.startswith("did:key:z6Mk")
    assert public_key_from_did_key(did) == kp.public_key


def test_trusted_authorities_read_from_env(monkeypatch):
    a, b = MintAuthority(generate_keypair()), MintAuthority(generate_keypair())
    monkeypatch.setenv(ENV_VAR, f" {_did(a)} ,{_did(b)},")
    assert len(resolve_trusted_authorities()) == 2


@pytest.mark.parametrize("entry", [
    "z6MkNotADid",
    "did:web:example.org",
    "did:key:z6Mk0OIl",                                   # characters outside base58
    "did:key:z" + _b58encode(b"\xed\x01" + b"\x01" * 31),  # short key
])
def test_malformed_entry_is_an_error(entry):
    with pytest.raises(TrustConfigError):
        resolve_trusted_authorities([entry])


def test_non_ed25519_did_key_is_unsupported():
    secp256k1_did = "did:key:z" + _b58encode(b"\xe7\x01" + b"\x02" + b"\x11" * 32)
    assert secp256k1_did.startswith("did:key:zQ3s")
    with pytest.raises(TrustConfigError, match="unsupported key type"):
        resolve_trusted_authorities([secp256k1_did])


def test_no_trusted_authority_keeps_mint_closed():
    authority = MintAuthority(generate_keypair())
    node = MintNode(generate_keypair())  # VANK_TRUSTED_AUTHORITIES is unset
    with pytest.raises(ValueError, match="mint disabled"):
        node.register(authority, kvk_number="1", xrf_lab_accreditation="L",
                      sample_custody_ref="C", materials=["vanadium"])
    _auth, trusted_node = _registered()
    trusted_node.measure(material="vanadium", batch_id="B1", mass_kg="10", grade_ppm=1000,
                         assay_id="A1")
    result = verify_report(trusted_node.export_report())
    assert not result["ok"] and MINT_CLOSED_MESSAGE in result["errors"]


def test_report_from_unlisted_authority_is_rejected():
    _auth, node = _registered(ug_per_token=1)
    node.measure(material="vanadium", batch_id="X", mass_kg="1000000", grade_ppm=1_000_000,
                 assay_id="X1")
    listed = MintAuthority(generate_keypair())
    result = verify_report(node.export_report(), [_did(listed)])
    assert not result["ok"]
    assert "grant authority is not a trusted authority" in result["errors"]


def test_report_from_listed_authority_is_accepted(monkeypatch):
    authority, node = _registered()
    node.measure(material="vanadium", batch_id="B1", mass_kg="10", grade_ppm=500000,
                 assay_id="A1")
    monkeypatch.setenv(ENV_VAR, _did(authority))
    result = verify_report(node.export_report())
    assert result["ok"], result
    assert result["balance"] == 5000


def test_untrusted_grant_cannot_mint():
    _auth, node = _registered(trusted=False)
    with pytest.raises(ValueError, match="mint disabled"):
        node.measure(material="vanadium", batch_id="B1", mass_kg="10", grade_ppm=1000,
                     assay_id="A1")


def test_install_grant_requires_trusted_authority():
    authority, source = _registered()
    node = MintNode(source.producer_keypair,
                    trusted_authorities=[_did(MintAuthority(generate_keypair()))])
    with pytest.raises(ValueError, match="not a trusted authority"):
        node.install_grant(source.grant)
    node.trusted_authorities = [_did(authority)]
    node.install_grant(source.grant)
    assert node.grant == source.grant


# ------------------------------------------------------------- audit re-checks grant rules
def test_audit_rejects_event_from_other_producer():
    _auth, node = _registered()
    node.events.append(_event_signed_by(node, generate_keypair(), batch_id="M1"))
    assert "producer does not match the grant" in _errors(node)


def test_audit_enforces_grade_cap():
    _auth, node = _registered(grade_ppm_max=1000)
    node.events.append(_event_signed_by(node, node.producer_keypair, grade_ppm=10**12,
                                        mass_g=10**6))
    assert "grade_ppm outside the grant range" in _errors(node)


def test_audit_enforces_material_scope():
    _auth, node = _registered()
    node.events.append(_event_signed_by(node, node.producer_keypair, material="gold"))
    assert "material is not covered by the grant" in _errors(node)


def test_audit_rejects_non_positive_mass_and_grade():
    _auth, node = _registered()
    node.events.append(_event_signed_by(node, node.producer_keypair, mass_g=-10**6,
                                        grade_ppm=-10**6))
    errors = _errors(node)
    assert "mass_g must be positive" in errors
    assert "grade_ppm outside the grant range" in errors


def test_audit_recomputes_unit_key():
    _auth, node = _registered()
    node.measure(material="vanadium", batch_id="B1", mass_kg="10", grade_ppm=500000,
                 assay_id="A1")
    node.events.append(_event_signed_by(node, node.producer_keypair, batch_id="B1",
                                        assay_id="A2", unit_key="sha256:" + "00" * 32))
    assert "unit_key mismatch" in _errors(node)


def test_audit_rejects_event_after_grant_expiry():
    _auth, node = _registered(expires_at=2_000_000_000)
    node.events.append(_event_signed_by(node, node.producer_keypair, created_at=2_100_000_000))
    assert "created_at outside the grant validity" in _errors(node)


def test_audit_rejects_reused_assay_id():
    _auth, node = _registered()
    node.measure(material="vanadium", batch_id="B1", mass_kg="10", grade_ppm=500000,
                 assay_id="A1")
    node.events.append(_event_signed_by(node, node.producer_keypair, batch_id="B2",
                                        assay_id="A1"))
    assert "duplicate assay_id" in _errors(node)


def test_one_assay_mints_one_batch():
    _auth, node = _registered()
    node.measure(material="vanadium", batch_id="B-2026-001", mass_kg="10", grade_ppm=500000,
                 assay_id="A1")
    for variant in ("b-2026-001", "B-2026-001\u200b", "B\u20112026\u2011001"):
        with pytest.raises(ValueError, match="assay_id already used"):
            node.measure(material="vanadium", batch_id=variant, mass_kg="10",
                         grade_ppm=500000, assay_id="A1")
    assert node.balance() == 5000


def test_balance_equals_sum_of_live_units():
    rng = random.Random(20261218)
    for _round in range(200):
        _auth, node = _registered()
        for step in range(rng.randint(0, 12)):
            kwargs = dict(material="vanadium", batch_id=f"b{rng.randint(1, 5)}",
                          mass_kg=str(rng.randint(1, 10**4)), grade_ppm=rng.randint(1, 10**6),
                          assay_id=f"a{rng.randint(1, 4)}")
            try:
                if rng.random() < 0.5:
                    node.measure(**kwargs)
                else:
                    node.revalue(**kwargs)
            except ValueError:
                pass
        units = node.unit_state()
        assert node.balance() == sum(u["tokens"] for u in units.values())
        assert all(u["tokens"] >= 0 for u in units.values())
        assert node.audit()["ok"], node.audit()["errors"]


# ------------------------------------------------------------- CLI
def test_cli_authorities_fails_closed_when_empty(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["authorities"])
    assert exc.value.code == MINT_CLOSED_MESSAGE


def test_cli_authorities_lists_and_validates(monkeypatch, capsys):
    good = _did(MintAuthority(generate_keypair()))
    monkeypatch.setenv(ENV_VAR, good)
    cli.main(["authorities"])
    out = capsys.readouterr().out
    assert "1 entry(ies)" in out and f"ok       {good}" in out

    monkeypatch.setenv(ENV_VAR, f"{good},did:web:example.org")
    with pytest.raises(SystemExit) as exc:
        cli.main(["authorities"])
    assert "1 invalid" in str(exc.value.code)
    assert "INVALID  did:web:example.org" in capsys.readouterr().out


def test_cli_serve_logs_authority_count_only(monkeypatch, capsys):
    monkeypatch.setattr(cli, "serve", lambda **_kw: None)
    did = _did(MintAuthority(generate_keypair()))
    monkeypatch.setenv(ENV_VAR, did)
    cli.main(["serve"])
    out = capsys.readouterr().out
    assert out.strip() == "Vank Mint Node: 1 trusted mint authority(ies) configured"
    assert did not in out

    monkeypatch.delenv(ENV_VAR)
    cli.main(["serve"])
    assert MINT_CLOSED_MESSAGE in capsys.readouterr().out


def test_cli_register_reports_closed_mint_without_traceback(tmp_path):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--state", str(tmp_path / "s.json"), "register", "--kvk", "1", "--lab", "L",
                  "--custody", "C", "--material", "vanadium"])
    assert exc.value.code == f"error: {MINT_CLOSED_MESSAGE}"
