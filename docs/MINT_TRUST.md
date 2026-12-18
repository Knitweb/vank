# Trusted mint authorities

A mint grant is signed by an authority key. A node only accepts grants, mints, and
reports from authorities it explicitly trusts. The list of trusted authorities is
configuration, not code.

## Configuration

`VANK_TRUSTED_AUTHORITIES` holds a comma-separated list of Ed25519 `did:key`
identifiers. It is read from the environment of the running process.

```bash
export VANK_TRUSTED_AUTHORITIES="did:key:z6MksD4gSnCZJvQndKQuZwhR3zgFArTn8u5hNgXMMy4jBU8T"
```

Several authorities:

```bash
export VANK_TRUSTED_AUTHORITIES="did:key:z6MksD4gSnCZJvQndKQuZwhR3zgFArTn8u5hNgXMMy4jBU8T,did:key:z6MkhmKwHhLW1yxhLhNhozA52WxftwfTLVDhZ2Dsan4UVrM1"
```

The DIDs on this page are synthetic examples derived from public test seeds. Do not
trust them on a real network.

Rules:

- Only Ed25519 `did:key` values are supported. They start with `did:key:z6Mk`.
  Other key types, such as secp256k1 (`did:key:zQ3s...`), are rejected.
- Spaces around entries and empty entries are ignored. Any other malformed entry is
  an error; it is never silently skipped.
- vank has no separate config file. The `--state` file holds keys and events, not
  configuration.

## Fail closed

When the list is empty or unset, the mint is closed:

- `install-grant`, `register`, `measure`, and `revalue` refuse with
  `mint staat dicht: geen vertrouwde autoriteit ingesteld / mint disabled: no trusted authority configured`;
- `verify_report` and `audit` report the same message as an error.

A grant from an authority that is not on the list is refused with
`grant authority is not a trusted authority`.

The local demo authority (`vank serve` / `vank register` without
`--no-demo-authority`) is not trusted automatically. For a local experiment you can
add its `did:key` to the list; never do that on a real network, because its private
key sits in the local state file.

## Check the configuration: `vank authorities`

```console
$ vank authorities
VANK_TRUSTED_AUTHORITIES: 1 entry(ies)
  ok       did:key:z6MksD4gSnCZJvQndKQuZwhR3zgFArTn8u5hNgXMMy4jBU8T  (Ed25519)
```

Exit code 0 means every entry is valid. With no entries:

```console
$ vank authorities
mint staat dicht: geen vertrouwde autoriteit ingesteld / mint disabled: no trusted authority configured
```

With an invalid entry, each entry is listed and the command exits non-zero:

```console
$ vank authorities
VANK_TRUSTED_AUTHORITIES: 2 entry(ies)
  ok       did:key:z6MksD4gSnCZJvQndKQuZwhR3zgFArTn8u5hNgXMMy4jBU8T  (Ed25519)
  INVALID  did:web:example.org  not a did:key (expected did:key:z...)
1 invalid trusted authority entry(ies); fix VANK_TRUSTED_AUTHORITIES
```

Possible entry errors:

| Message | Meaning |
|---|---|
| `not a did:key (expected did:key:z...)` | wrong DID method or prefix |
| `unsupported key type: only Ed25519 did:key (did:key:z6Mk...) is supported` | a `did:key` for another key type |
| `invalid base58 character ...` | a typo in the identifier |
| `malformed did:key: an Ed25519 key is 32 bytes` | a truncated identifier |

## Startup line

`vank serve` prints one line with the number of trusted authorities. It never prints
key material:

```console
$ vank serve
Vank Mint Node: 1 trusted mint authority(ies) configured
```

With no authorities the same line ends with the "mint disabled" message. An invalid
entry stops the server with `invalid VANK_TRUSTED_AUTHORITIES: <reason>`. Calling
`vank.server.serve()` directly from Python skips this line.

## Python API

```python
from vank.core import MintNode, verify_report

node = MintNode(producer_keypair, trusted_authorities=["did:key:z6Mk..."])
result = verify_report(report, trusted_authorities=["did:key:z6Mk..."])
```

`trusted_authorities=None` (the default) reads `VANK_TRUSTED_AUTHORITIES`.
`vank.trust.did_key_from_public_key` converts a vank (base64 Ed25519) public key to
its `did:key`.

## What the audit checks

`MintNode.audit()` and `verify_report()` re-check every stored event against the
grant, not only its signature and token math:

- the grant authority is trusted and the grant signature is valid;
- the event producer is the grant's producer;
- the material is covered by the grant;
- `mass_g > 0` and `0 < grade_ppm <= grade_ppm_max`;
- `unit_key` matches the producer, material, and batch;
- `created_at` lies within the grant's `issued_at .. expires_at`;
- a mint is positive and each `assay_id` mints at most one batch.
