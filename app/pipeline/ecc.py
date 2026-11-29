"""ECDSA signature checks for keys the `cryptography` library refuses: curves
given by explicit parameters (Brainpool and others, as many Country Signing
CAs and Document Signers — Germany's among them — encode their keys).

Verification only: no secret is involved, so plain Python integers are fine.
"""
from __future__ import annotations

import hashlib

from asn1crypto import core, keys


class _EcdsaSig(core.Sequence):
    _fields = [("r", core.Integer), ("s", core.Integer)]


# Named curves cryptography lacks, by OID: (p, a, b, gx, gy, n)
_NAMED = {
    # brainpoolP256r1
    "1.3.36.3.3.2.8.1.1.7": (
        0xA9FB57DBA1EEA9BC3E660A909D838D726E3BF623D52620282013481D1F6E5377,
        0x7D5A0975FC2C3057EEF67530417AFFE7FB8055C126DC5C6CE94A4B44F330B5D9,
        0x26DC5C6CE94A4B44F330B5D9BBD77CBF958416295CF7E1CE6BCCDC18FF8C07B6,
        0x8BD2AEB9CB7E57CB2C4B482FFC81B7AFB9DE27E1E3BD23C23A4453BD9ACE3262,
        0x547EF835C3DAC4FD97F8461A14611DC9C27745132DED8E545C1D54C72F046997,
        0xA9FB57DBA1EEA9BC3E660A909D838D718C397AA3B561A6F7901E0E82974856A7),
    # brainpoolP384r1
    "1.3.36.3.3.2.8.1.1.11": (
        0x8CB91E82A3386D280F5D6F7E50E641DF152F7109ED5456B412B1DA197FB71123ACD3A729901D1A71874700133107EC53,
        0x7BC382C63D8C150C3C72080ACE05AFA0C2BEA28E4FB22787139165EFBA91F90F8AA5814A503AD4EB04A8C7DD22CE2826,
        0x04A8C7DD22CE28268B39B55416F0447C2FB77DE107DCD2A62E880EA53EEB62D57CB4390295DBC9943AB78696FA504C11,
        0x1D1C64F068CF45FFA2A63A81B7C13F6B8847A3E77EF14FE3DB7FCAFE0CBD10E8E826E03436D646AAEF87B2E247D4AF1E,
        0x8ABE1D7520F9C2A45CB1EB8E95CFD55262B70B29FEEC5864E19C054FF99129280E4646217791811142820341263C5315,
        0x8CB91E82A3386D280F5D6F7E50E641DF152F7109ED5456B31F166E6CAC0425A7CF3AB6AF6B7FC3103B883202E9046565),
    # brainpoolP512r1
    "1.3.36.3.3.2.8.1.1.13": (
        0xAADD9DB8DBE9C48B3FD4E6AE33C9FC07CB308DB3B3C9D20ED6639CCA703308717D4D9B009BC66842AECDA12AE6A380E62881FF2F2D82C68528AA6056583A48F3,
        0x7830A3318B603B89E2327145AC234CC594CBDD8D3DF91610A83441CAEA9863BC2DED5D5AA8253AA10A2EF1C98B9AC8B57F1117A72BF2C7B9E7C1AC4D77FC94CA,
        0x3DF91610A83441CAEA9863BC2DED5D5AA8253AA10A2EF1C98B9AC8B57F1117A72BF2C7B9E7C1AC4D77FC94CADC083E67984050B75EBAE5DD2809BD638016F723,
        0x81AEE4BDD82ED9645A21322E9C4C6A9385ED9F70B5D916C1B43B62EEF4D0098EFF3B1F78E2D0D48D50D1687B93B97D5F7C6D5047406A5E688B352209BCB9F822,
        0x7DDE385D566332ECC0EABFA9CF7822FDF209F70024A57B1AA000C55B881F8111B2DCDE494A5F485E5BCA4BD88A2763AED1CA2B2FA8F0540678CD1E0F3AD80892,
        0xAADD9DB8DBE9C48B3FD4E6AE33C9FC07CB308DB3B3C9D20ED6639CCA70330870553E5C414CA92619418661197FAC10471DB1D381085DDADDB58796829CA90069),
}


def _point(data: bytes, p: int, a: int, b: int) -> tuple[int, int]:
    if data[0] == 4:
        n = (len(data) - 1) // 2
        return int.from_bytes(data[1:1 + n], "big"), int.from_bytes(data[1 + n:], "big")
    if data[0] in (2, 3) and p % 4 == 3:
        x = int.from_bytes(data[1:], "big")
        y = pow((x * x * x + a * x + b) % p, (p + 1) // 4, p)
        if (y & 1) != (data[0] & 1):
            y = p - y
        return x, y
    raise ValueError("unsupported point encoding")


def _curve(params) -> tuple[int, int, int, tuple[int, int], int]:  # noqa: ANN001
    if params.name == "named":
        oid = params.chosen.dotted
        if oid not in _NAMED:
            raise ValueError(f"unknown curve {oid}")
        p, a, b, gx, gy, n = _NAMED[oid]
        return p, a, b, (gx, gy), n
    if params.name != "specified":
        raise ValueError("implicit curve parameters")
    spec = params.chosen
    p = int(spec["field_id"]["parameters"].native)
    a = int.from_bytes(spec["curve"]["a"].native, "big")
    b = int.from_bytes(spec["curve"]["b"].native, "big")
    g = _point(spec["base"].native, p, a, b)
    return p, a, b, g, int(spec["order"].native)


def _add(P, Q, p, a):  # noqa: ANN001, ANN202
    if P is None:
        return Q
    if Q is None:
        return P
    if P[0] == Q[0] and (P[1] + Q[1]) % p == 0:
        return None
    if P == Q:
        lam = (3 * P[0] * P[0] + a) * pow(2 * P[1], -1, p) % p
    else:
        lam = (Q[1] - P[1]) * pow(Q[0] - P[0], -1, p) % p
    x = (lam * lam - P[0] - Q[0]) % p
    return x, (lam * (P[0] - x) - P[1]) % p


def _mul(k, P, p, a):  # noqa: ANN001, ANN202
    R = None
    while k:
        if k & 1:
            R = _add(R, P, p, a)
        P = _add(P, P, p, a)
        k >>= 1
    return R


def verify(spki_der: bytes, signature_der: bytes, data: bytes, hash_name: str) -> bool:
    """ECDSA over `data` (hashed with `hash_name`) by the key in SubjectPublicKeyInfo DER."""
    info = keys.PublicKeyInfo.load(spki_der)
    if info["algorithm"]["algorithm"].native != "ec":
        raise ValueError("not an EC key")
    p, a, b, G, n = _curve(info["algorithm"]["parameters"])
    Q = _point(info["public_key"].native if isinstance(info["public_key"].native, bytes)
               else bytes(info["public_key"]), p, a, b)
    sig = _EcdsaSig.load(signature_der)
    r, s = int(sig["r"].native), int(sig["s"].native)
    if not (0 < r < n and 0 < s < n):
        return False
    e = int.from_bytes(hashlib.new(hash_name, data).digest(), "big")
    shift = max(0, len(hashlib.new(hash_name).digest()) * 8 - n.bit_length())
    e >>= shift
    w = pow(s, -1, n)
    X = _add(_mul(e * w % n, G, p, a), _mul(r * w % n, Q, p, a), p, a)
    return X is not None and X[0] % n == r
