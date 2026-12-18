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
- A repeated entry counts once. `vank authorities` marks it with a warning and
  `vank serve` prints a warning on stderr; both report the same number of authorities.
- `did:key` has no checksum. A typo that replaces one character by another valid base58
  character gives a different, well-formed key, which passes every format check. Compare
  each entry exactly with the published DID.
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
`--no-demo-authority`) is not trusted automatically. `vank register` then refuses and
prints the demo authority's `did:key`, together with the next step: on a real node, have
the mint authority sign a grant (`vank grant sign`, below) and install it with
`vank install-grant`. For a local experiment you can add the demo `did:key` to the list;
never do that on a real network, because its private key sits in the local state file.

## Check the configuration: `vank authorities`

```console
$ vank authorities
VANK_TRUSTED_AUTHORITIES: 1 entry(ies)
  1  ok       did:key:z6MksD4gSnCZJvQndKQuZwhR3zgFArTn8u5hNgXMMy4jBU8T  (Ed25519)
1 trusted mint authority(ies) configured
```

Exit code 0 means every entry is valid. With no entries:

```console
$ vank authorities
mint staat dicht: geen vertrouwde autoriteit ingesteld / mint disabled: no trusted authority configured
```

An invalid entry can be anything that was pasted into the variable, including a private
key, so it is never printed in full. It is shown masked: at most its first 8 characters,
then its length. Each entry is listed and the command exits non-zero:

```console
$ vank authorities
VANK_TRUSTED_AUTHORITIES: 3 entry(ies)
  1  ok       did:key:z6MksD4gSnCZJvQndKQuZwhR3zgFArTn8u5hNgXMMy4jBU8T  (Ed25519)
  2  INVALID  did:web:… (19 chars)  not a did:key (expected did:key:z...)
  3  warning  did:key:z6MksD4gSnCZJvQndKQuZwhR3zgFArTn8u5hNgXMMy4jBU8T  repeats entry 1; ignored
1 invalid trusted authority entry(ies); fix VANK_TRUSTED_AUTHORITIES
```

Possible entry errors:

| Message | Typical cause |
|---|---|
| `not a did:key (expected did:key:z...)` | another DID method (`did:web:...`), the `did:key:` prefix is missing, quotes are part of the value (a plist or `docker --env-file` keeps them), or a private key was pasted |
| `unsupported key type: only Ed25519 did:key (did:key:z6Mk...) is supported` | a `did:key` for another key type, such as P-256 (`did:key:zDn...`) or secp256k1 (`did:key:zQ3s...`) |
| `invalid base58 character ...` | a character that base58 does not use: `0`, `O`, `I`, `l`, a space inside the DID, `#` from a verification-method id, `;` or a newline used as a separator |
| `malformed did:key: an Ed25519 did:key has 56 characters, this one has N` | a truncated or extended copy |

A typo with a valid base58 character is not in this table: it yields a well-formed key
and is reported as `ok`. See the rule about exact comparison above.

## Startup line

`vank serve` prints one line with the number of trusted authorities. It never prints
key material:

```console
$ vank serve
Vank Mint Node: 1 trusted mint authority(ies) configured
```

With no authorities the same line ends with the "mint disabled" message. A repeated
entry adds a warning on stderr and counts once. An invalid entry stops the server with
`invalid VANK_TRUSTED_AUTHORITIES: entry N (<masked entry>): <reason>`. Calling
`vank.server.serve()` directly from Python skips this line.

## Signing a grant: `vank grant sign`

The authority signs a grant for a node's producer key with its own Ed25519 key. The
output is the JSON that `vank install-grant` reads.

```console
$ vank grant sign --key root-key.pem --producer <producer public key> \
    --kvk 12345678 --lab L001 --custody C-1 --material vanadium --output grant.json
passphrase for root-key.pem:
{{
  "authority": "{A}",
  "grant_id": "sha256:...",
  "ok": true,
  "output": "grant.json"
}}
```

- The key file is an encrypted Ed25519 key in one of two formats:
  - PEM (PKCS#8), for example from
    `openssl genpkey -algorithm ed25519 -aes-256-cbc -out root-key.pem`;
  - OpenSSH (`-----BEGIN OPENSSH PRIVATE KEY-----`), for example from
    `ssh-keygen -t ed25519 -f root-key`. This is the simplest route on macOS, where the
    system `openssl` (LibreSSL) has no Ed25519. Decrypting it uses the `bcrypt` package,
    which is a dependency of vank.

  The passphrase is read with `getpass`: it is not echoed, not stored and not logged.
- An unencrypted key file, in either format, is refused unless `--insecure-unencrypted` is
  given. Use that flag only for test keys.
- Any key type other than Ed25519 (RSA, ECDSA, ...) is refused with
  `the key is <type>, not an Ed25519 private key`.
- `--producer` is the node's producer public key (base64), as shown by `vank audit` on
  the node. `--ug-per-token`, `--grade-ppm-max` and `--expires-at` (Unix time) are
  optional, as for `vank register`.
- The `authority` field shows the signing key's `did:key`. It must match an entry in
  `VANK_TRUSTED_AUTHORITIES` on the node.

## Rotation and grant history

A node keeps a grant history. Installing a newer grant makes it the active grant from that
moment (`valid_from`); the earlier grant stays in the history. The audit checks each event
against the grant that was active when the event was made, so events from before a
rotation remain valid. An event that uses a grant after it was superseded is reported as
`grant was superseded before created_at`.

The audit still checks that each grant used by an event comes from a trusted authority.
Keep the previous authority in `VANK_TRUSTED_AUTHORITIES` for as long as events under its
grants must verify. Removing it, for example after a key compromise, makes those events
fail the audit (`grant[N]: grant authority is not a trusted authority`).

A grant that is older than the active grant is refused by `install-grant`. State files and
reports from earlier versions, with a single `grant`, load as a history of one grant.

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
grant it was made under, not only its signature and token math. `vank audit` exits with
code 1 when the result is not `"ok": true`.

- the grant authority is trusted and the grant signature is valid;
- the event producer is the grant's producer;
- the material is covered by the grant;
- `mass_g > 0` and `0 < grade_ppm <= grade_ppm_max`;
- `unit_key` matches the producer, material, and batch;
- `created_at` lies within the grant's `issued_at .. expires_at`, and not after a later
  grant in the history became active;
- a mint is positive and each `assay_id` mints at most one batch.
