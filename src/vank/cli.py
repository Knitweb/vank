"""Command-line interface for the Vank mint node."""
from __future__ import annotations

import argparse
import base64
import getpass
import json
import sys
from pathlib import Path
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from vank.core import (
    DEFAULT_GRADE_PPM_MAX,
    DEFAULT_UG_PER_TOKEN,
    MintAuthority,
    MintGrant,
    load_state,
    save_state,
)
from vank.crypto import KeyPair
from vank.server import serve
from vank.trust import (
    ENV_VAR,
    MINT_CLOSED_MESSAGE,
    did_key_from_public_key,
    inspect_trusted_authorities,
    mask_entry,
)


def _load(args: argparse.Namespace):
    return load_state(args.state, demo_authority=not getattr(args, "no_demo_authority", False))


def _print(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


def cmd_serve(args: argparse.Namespace) -> None:
    entries = inspect_trusted_authorities()
    for entry in entries:
        if entry.error is not None:
            raise SystemExit(
                f"invalid {ENV_VAR}: entry {entry.index} ({mask_entry(entry.text)}): {entry.error}"
            )
    for entry in entries:
        if entry.duplicate_of is not None:
            print(f"warning: {ENV_VAR} entry {entry.index} repeats entry {entry.duplicate_of}; "
                  "ignored", file=sys.stderr)
    count = sum(entry.counts for entry in entries)
    # One line, count only: never log key material.
    suffix = f" ({MINT_CLOSED_MESSAGE})" if count == 0 else ""
    print(f"Vank Mint Node: {count} trusted mint authority(ies) configured{suffix}")
    serve(
        host=args.host,
        port=args.port,
        state_path=args.state,
        demo_authority=not args.no_demo_authority,
    )


_GRANT_HINT = (
    "have the mint authority sign a grant for this node's producer key "
    "(vank grant sign) and install it with vank install-grant"
)


def cmd_register(args: argparse.Namespace) -> None:
    state = _load(args)
    if state.authority is None:
        raise SystemExit(f"error: no local demo authority; {_GRANT_HINT}")
    try:
        grant = state.node.register(
            state.authority,
            kvk_number=args.kvk,
            xrf_lab_accreditation=args.lab,
            sample_custody_ref=args.custody,
            materials=args.material,
            ug_per_token=args.ug_per_token,
            grade_ppm_max=args.grade_ppm_max,
        )
    except ValueError as exc:
        if str(exc) != "grant authority is not a trusted authority":
            raise
        demo = did_key_from_public_key(state.authority.keypair.public_key)
        raise SystemExit(
            f"error: the local demo authority ({demo}) is not in {ENV_VAR}. "
            f"For a real node, {_GRANT_HINT}. For a local experiment only, add the demo "
            f"authority's did:key to {ENV_VAR}."
        ) from None
    save_state(state, args.state)
    _print({"ok": True, "grant": grant.to_dict()})


def cmd_install_grant(args: argparse.Namespace) -> None:
    state = _load(args)
    with Path(args.grant_json).open("r", encoding="utf-8") as f:
        grant = MintGrant.from_dict(json.load(f))
    state.node.install_grant(grant)
    save_state(state, args.state)
    _print({"ok": True, "grant_id": grant.grant_id})


def cmd_measure(args: argparse.Namespace) -> None:
    state = _load(args)
    event = state.node.measure(
        material=args.material,
        batch_id=args.batch_id,
        mass_kg=args.mass_kg,
        grade_ppm=args.grade_ppm,
        assay_id=args.assay_id,
    )
    save_state(state, args.state)
    _print({"ok": True, "event": event.to_dict(), "balance": state.node.balance()})


def cmd_revalue(args: argparse.Namespace) -> None:
    state = _load(args)
    event = state.node.revalue(
        material=args.material,
        batch_id=args.batch_id,
        mass_kg=args.mass_kg,
        grade_ppm=args.grade_ppm,
        assay_id=args.assay_id,
    )
    save_state(state, args.state)
    _print({"ok": True, "event": event.to_dict(), "balance": state.node.balance()})


def cmd_balance(args: argparse.Namespace) -> None:
    state = _load(args)
    _print({"balance": state.node.balance(), "unit_count": len(state.node.unit_state())})


def cmd_audit(args: argparse.Namespace) -> None:
    state = _load(args)
    report = state.node.audit()
    _print(report)
    if not report["ok"]:
        raise SystemExit(1)


def cmd_authorities(args: argparse.Namespace) -> None:
    """List and validate the trusted mint authorities; exit non-zero if the mint is closed.

    Valid entries are public DIDs and are shown in full. An invalid entry may be anything that
    was pasted, including a private key, so it is only shown in masked form.
    """
    entries = inspect_trusted_authorities()
    if not entries:
        raise SystemExit(MINT_CLOSED_MESSAGE)
    print(f"{ENV_VAR}: {len(entries)} entry(ies)")
    for entry in entries:
        if entry.error is not None:
            print(f"  {entry.index}  INVALID  {mask_entry(entry.text)}  {entry.error}")
        elif entry.duplicate_of is not None:
            print(f"  {entry.index}  warning  {entry.text}  "
                  f"repeats entry {entry.duplicate_of}; ignored")
        else:
            print(f"  {entry.index}  ok       {entry.text}  (Ed25519)")
    invalid = sum(entry.error is not None for entry in entries)
    if invalid:
        raise SystemExit(f"{invalid} invalid trusted authority entry(ies); fix {ENV_VAR}")
    print(f"{sum(entry.counts for entry in entries)} trusted mint authority(ies) configured")


_OPENSSH_HEADER = b"-----BEGIN OPENSSH PRIVATE KEY-----"


def _key_kind(key: object) -> str:
    if isinstance(key, rsa.RSAPrivateKey):
        return "an RSA key"
    if isinstance(key, ec.EllipticCurvePrivateKey):
        return f"an ECDSA key ({key.curve.name})"
    if isinstance(key, dsa.DSAPrivateKey):
        return "a DSA key"
    if isinstance(key, ed448.Ed448PrivateKey):
        return "an Ed448 key"
    return f"a {type(key).__name__}"


def _load_authority_key(path: str, allow_unencrypted: bool) -> Ed25519PrivateKey:
    """Load an Ed25519 private key from a PEM (PKCS#8) or OpenSSH key file.

    An encrypted key asks for its passphrase; the passphrase is read without echo and is
    never printed or stored.
    """
    data = Path(path).read_bytes()
    openssh = data.lstrip().startswith(_OPENSSH_HEADER)
    load = serialization.load_ssh_private_key if openssh else serialization.load_pem_private_key
    try:
        key = load(data, password=None)
    except TypeError:
        passphrase = getpass.getpass(f"passphrase for {path}: ").encode("utf-8")
        try:
            key = load(data, password=passphrase)
        except ValueError:
            raise ValueError("cannot decrypt the key file (wrong passphrase?)") from None
        except UnsupportedAlgorithm:
            raise ValueError(
                "cannot decrypt an OpenSSH key without the bcrypt package (pip install bcrypt)"
            ) from None
        finally:
            del passphrase
    except UnsupportedAlgorithm:
        raise ValueError(
            "unsupported key type; vank grant sign needs an Ed25519 key "
            "(for example ssh-keygen -t ed25519)"
        ) from None
    except ValueError:
        raise ValueError("cannot read the key file as a PEM or OpenSSH private key") from None
    else:
        if not allow_unencrypted:
            raise ValueError(
                "the key file is not encrypted; use an encrypted key file (PEM or OpenSSH), "
                "or pass --insecure-unencrypted for a test key"
            )
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError(
            f"the key is {_key_kind(key)}, not an Ed25519 private key; "
            "vank grant sign needs an Ed25519 key (for example ssh-keygen -t ed25519)"
        )
    return key


def cmd_grant_sign(args: argparse.Namespace) -> None:
    """Sign a mint grant with an external authority key; the output is what install-grant reads."""
    try:
        did_key_from_public_key(args.producer)
    except ValueError:
        raise ValueError("--producer must be a base64 Ed25519 public key (32 bytes)") from None
    key = _load_authority_key(args.key, args.insecure_unencrypted)
    raw_private = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    raw_public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    public_b64 = base64.b64encode(raw_public).decode("ascii")
    authority = MintAuthority(KeyPair(base64.b64encode(raw_private).decode("ascii"), public_b64))
    del key, raw_private
    grant = authority.issue_grant(
        producer_public_key=args.producer,
        kvk_number=args.kvk,
        xrf_lab_accreditation=args.lab,
        sample_custody_ref=args.custody,
        materials=args.material,
        ug_per_token=args.ug_per_token,
        grade_ppm_max=args.grade_ppm_max,
        expires_at=args.expires_at,
    )
    output = Path(args.output)
    output.write_text(json.dumps(grant.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                      encoding="utf-8")
    _print({"ok": True, "grant_id": grant.grant_id, "authority": did_key_from_public_key(public_b64),
            "output": str(output)})


def cmd_export(args: argparse.Namespace) -> None:
    state = _load(args)
    report = state.node.export_report()
    output = Path(args.output)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _print({"ok": True, "output": str(output), "audit": report["audit"]})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vank", description="Vank mint node")
    parser.add_argument("--state", default=None, help="state file (default ~/.vank/mint-node.json)")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="run GUI + JSON API")
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8799)
    serve_p.add_argument("--no-demo-authority", action="store_true")
    serve_p.set_defaults(func=cmd_serve)

    reg = sub.add_parser("register", help="certify this producer and create a mint grant")
    reg.add_argument("--kvk", required=True)
    reg.add_argument("--lab", required=True)
    reg.add_argument("--custody", required=True)
    reg.add_argument("--material", action="append", required=True)
    reg.add_argument("--ug-per-token", type=int, default=DEFAULT_UG_PER_TOKEN)
    reg.add_argument("--grade-ppm-max", type=int, default=DEFAULT_GRADE_PPM_MAX)
    reg.add_argument("--no-demo-authority", action="store_true")
    reg.set_defaults(func=cmd_register)

    install = sub.add_parser("install-grant", help="install an out-of-band mint grant JSON")
    install.add_argument("grant_json")
    install.add_argument("--no-demo-authority", action="store_true")
    install.set_defaults(func=cmd_install_grant)

    measure = sub.add_parser("measure", help="report an XRF measurement and mint")
    measure.add_argument("material")
    measure.add_argument("batch_id")
    measure.add_argument("mass_kg")
    measure.add_argument("grade_ppm", type=int)
    measure.add_argument("assay_id")
    measure.set_defaults(func=cmd_measure)

    revalue = sub.add_parser("revalue", help="process a downward re-assay burn")
    revalue.add_argument("material")
    revalue.add_argument("batch_id")
    revalue.add_argument("mass_kg")
    revalue.add_argument("grade_ppm", type=int)
    revalue.add_argument("assay_id")
    revalue.set_defaults(func=cmd_revalue)

    balance = sub.add_parser("balance", help="show current VANK balance")
    balance.set_defaults(func=cmd_balance)

    audit = sub.add_parser("audit", help="verify grant, events and token math")
    audit.set_defaults(func=cmd_audit)

    authorities = sub.add_parser(
        "authorities", help=f"list and validate the trusted mint authorities ({ENV_VAR})"
    )
    authorities.set_defaults(func=cmd_authorities)

    grant_p = sub.add_parser("grant", help="mint grants issued by an authority key")
    grant_sub = grant_p.add_subparsers(dest="grant_command", required=True)
    sign = grant_sub.add_parser(
        "sign", help="sign a mint grant for a producer with an Ed25519 authority key"
    )
    sign.add_argument("--key", required=True,
                      help="authority private key: encrypted PEM (PKCS#8) or OpenSSH "
                           "(ssh-keygen -t ed25519); asks for the passphrase")
    sign.add_argument("--producer", required=True,
                      help="producer public key (base64), as shown by `vank audit` on the node")
    sign.add_argument("--kvk", required=True)
    sign.add_argument("--lab", required=True)
    sign.add_argument("--custody", required=True)
    sign.add_argument("--material", action="append", required=True)
    sign.add_argument("--ug-per-token", type=int, default=DEFAULT_UG_PER_TOKEN)
    sign.add_argument("--grade-ppm-max", type=int, default=DEFAULT_GRADE_PPM_MAX)
    sign.add_argument("--expires-at", type=int, default=None, help="Unix time; default: no expiry")
    sign.add_argument("--output", "-o", required=True, help="grant JSON for vank install-grant")
    sign.add_argument("--insecure-unencrypted", action="store_true",
                      help="accept an unencrypted key file (tests only)")
    sign.set_defaults(func=cmd_grant_sign)

    export = sub.add_parser("export", help="write a vank.report.v1 bundle")
    export.add_argument("output")
    export.set_defaults(func=cmd_export)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from None
