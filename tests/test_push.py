"""Tests for push.py (Web Push alerts). Needs python3-cryptography, like alerts themselves."""

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import push  # noqa: E402

if push.HAVE_CRYPTO:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# RFC 8291 section 5: the worked example.
RFC = {
    "plaintext": b"When I grow up, I want to be a watermelon",
    "as_private": "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw",
    "ua_private": "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94",
    "ua_public": "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
    "auth": "BTBZMqHH6r4Tts7J_aSIgg",
    "salt": "DGv6ra1nlYgDCS1FRnbzlw",
    "body": ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6Tlz"
             "AC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"),
}
APPLE = "https://web.push.apple.com/QGx1c3Rlci1hYmNkZWY"


def key_from(b64):
    return ec.derive_private_key(int.from_bytes(push.b64u_decode(b64), "big"), ec.SECP256R1())


def device():
    """A fake browser: its key pair and auth secret, and the subscription it would send."""
    key = ec.generate_private_key(ec.SECP256R1())
    auth = os.urandom(16)
    sub = {"endpoint": APPLE, "keys": {"p256dh": push.b64u(push._raw_public(key)), "auth": push.b64u(auth)}}
    return key, auth, sub


def decrypt(body, key, auth):
    """What the browser does (RFC 8291), to prove a device can read what we send."""
    salt, idlen = body[:16], body[20]
    as_public, ciphertext = body[21:21 + idlen], body[21 + idlen:]
    ua_public = push._raw_public(key)
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
    ikm = push._hkdf(auth, b"WebPush: info\x00" + ua_public + as_public, 32, shared)
    cek = push._hkdf(salt, b"Content-Encoding: aes128gcm\x00", 16, ikm)
    nonce = push._hkdf(salt, b"Content-Encoding: nonce\x00", 12, ikm)
    plain = AESGCM(cek).decrypt(nonce, ciphertext, None)
    assert plain.endswith(b"\x02")
    return plain[:-1]


@unittest.skipUnless(push.HAVE_CRYPTO, "python3-cryptography not installed")
class Crypto(unittest.TestCase):
    def test_rfc8291_example_exactly(self):
        body = push.encrypt(RFC["plaintext"], RFC["ua_public"], RFC["auth"],
                            salt=push.b64u_decode(RFC["salt"]), server_key=key_from(RFC["as_private"]))
        self.assertEqual(push.b64u(body), RFC["body"])

    def test_a_device_can_read_it(self):
        key, auth, sub = device()
        body = push.encrypt(b'{"title":"hi"}', sub["keys"]["p256dh"], sub["keys"]["auth"])
        self.assertEqual(decrypt(body, key, auth), b'{"title":"hi"}')
        other = push.encrypt(b'{"title":"hi"}', sub["keys"]["p256dh"], sub["keys"]["auth"])
        self.assertNotEqual(body, other, "fresh salt and key every time")

    def test_vapid_jwt_verifies_with_the_public_key(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "vapid.pem")
            v = push.Vapid.load_or_create(path)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(push.Vapid.load_or_create(path).public_b64, v.public_b64, "kept across restarts")
        header = v.authorization(APPLE + "/x", "mailto:me@example.com", now=1_800_000_000)
        t_part, k_part = header[len("vapid "):].split(", ")
        jwt, k = t_part[2:], k_part[2:]
        self.assertEqual(k, v.public_b64)
        head, claims, sig = jwt.split(".")
        self.assertEqual(json.loads(push.b64u_decode(head)), {"typ": "JWT", "alg": "ES256"})
        c = json.loads(push.b64u_decode(claims))
        self.assertEqual(c["aud"], "https://web.push.apple.com")
        self.assertLessEqual(c["exp"] - 1_800_000_000, 24 * 3600, "Apple refuses more than a day")
        raw = push.b64u_decode(sig)
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), push.b64u_decode(k))
        pub.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
        with self.assertRaises(InvalidSignature):
            pub.verify(der, f"{head}.{claims}x".encode(), ec.ECDSA(hashes.SHA256()))
        self.assertIn(b"PRIVATE KEY", v.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                          serialization.NoEncryption()))


class Endpoints(unittest.TestCase):
    def test_only_known_push_services_over_https(self):
        for good in (APPLE, "https://fcm.googleapis.com/fcm/send/abc:def",
                     "https://updates.push.services.mozilla.com/wpush/v2/gAAA",
                     "https://wns2-par02p.notify.windows.com/w/?token=BQYAAA"):
            self.assertTrue(push.endpoint_allowed(good), good)
        for bad in ("http://web.push.apple.com/x", "https://evil.example/x", "https://web.push.apple.com.evil.example/x",
                    "https://web.push.apple.com:8443/x", "https://user:pw@web.push.apple.com/x", "https://127.0.0.1/x",
                    "https://rom-jetson.example.ts.net:8443/api/control", "", None, "https://" + "a" * 2000,
                    "https://notify.windows.com.evil.example/x"):
            self.assertFalse(push.endpoint_allowed(bad), bad)

    @unittest.skipUnless(push.HAVE_CRYPTO, "python3-cryptography not installed")
    def test_subscription_shape(self):
        _, _, sub = device()
        self.assertEqual(push.clean_subscription(sub)["endpoint"], APPLE)
        for bad in (None, {}, {**sub, "endpoint": "https://evil.example/x"},
                    {**sub, "keys": {"p256dh": sub["keys"]["p256dh"], "auth": "short"}},
                    {**sub, "keys": {"p256dh": push.b64u(b"\x04" + b"\x01" * 64), "auth": sub["keys"]["auth"]}}):
            with self.assertRaises(ValueError, msg=str(bad)[:60]):
                push.clean_subscription(bad)


class FakeResponse(io.BytesIO):
    def __init__(self, status):
        super().__init__(b"")
        self.status = status


@unittest.skipUnless(push.HAVE_CRYPTO, "python3-cryptography not installed")
class Sending(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sent, self.answer = [], 201

    def opener(self, req, timeout):
        self.sent.append(req)
        if isinstance(self.answer, int) and self.answer >= 400:
            raise urllib.error.HTTPError(req.full_url, self.answer, "x", {}, None)
        if isinstance(self.answer, Exception):
            raise self.answer
        return FakeResponse(self.answer)

    def pusher(self):
        return push.Pusher(self.tmp.name, "https://dash.example", opener=self.opener)

    def test_send_is_encrypted_signed_and_readable(self):
        p = self.pusher()
        key, auth, sub = device()
        self.assertTrue(p.devices.add(sub, "phone")[0])
        sent, failed = p.send_now(p.payload("CPU hot", "92 °C", "hot"), "high")
        self.assertEqual((sent, failed), (1, 0))
        req = self.sent[0]
        self.assertEqual(req.full_url, APPLE)
        self.assertEqual(req.get_header("Content-encoding"), "aes128gcm")
        self.assertEqual(req.get_header("Urgency"), "high")
        self.assertTrue(req.get_header("Authorization").startswith("vapid t="))
        msg = json.loads(decrypt(req.data, key, auth))
        self.assertEqual((msg["title"], msg["body"]), ("CPU hot", "92 °C"))
        self.assertNotIn(b"CPU hot", req.data)

    def test_status_shows_no_endpoints(self):
        p = self.pusher()
        p.devices.add(device()[2], "phone")
        st = p.status()
        self.assertEqual(st["devices"], [{"id": push.endpoint_id(APPLE), "label": "phone"}])
        self.assertNotIn("web.push.apple.com", json.dumps(st))

    def test_broken_vapid_file_is_not_silently_replaced(self):
        path = os.path.join(self.tmp.name, "vapid.pem")
        with open(path, "w") as f:
            f.write("")
        with self.assertRaises(ValueError):
            push.Vapid.load_or_create(path)

    def test_gone_devices_are_forgotten(self):
        p = self.pusher()
        p.devices.add(device()[2])
        self.answer = 410
        self.assertEqual(p.send_now(p.payload("x", "y")), (0, 1))
        self.assertEqual(p.devices.all(), [])
        with open(os.path.join(self.tmp.name, "push.json")) as f:
            self.assertEqual(json.load(f), [])

    def test_other_failures_keep_the_device(self):
        p = self.pusher()
        p.devices.add(device()[2])
        for answer in (500, OSError("no route")):
            self.answer = answer
            self.assertEqual(p.send_now(p.payload("x", "y")), (0, 1))
        self.assertEqual(len(p.devices.all()), 1)

    def test_devices_are_capped_and_saved_privately(self):
        p = self.pusher()
        subs = [device()[2] for _ in range(push.MAX_DEVICES + 1)]
        for i, sub in enumerate(subs):
            sub["endpoint"] = f"{APPLE}{i}"
            ok, _ = p.devices.add(sub)
            self.assertEqual(ok, i < push.MAX_DEVICES)
        self.assertTrue(p.devices.add({**subs[0], "keys": subs[1]["keys"]})[0], "same endpoint: just updated")
        self.assertEqual(os.stat(os.path.join(self.tmp.name, "push.json")).st_mode & 0o777, 0o600)
        self.assertEqual(len(push.Devices(os.path.join(self.tmp.name, "push.json")).all()), push.MAX_DEVICES)

    def test_payload_stays_small(self):
        data = push.Pusher.payload("t" * 500, "é" * 5000)
        self.assertLessEqual(len(data), push.MAX_PAYLOAD)
        self.assertEqual(json.loads(data)["title"], "t" * 120)


if __name__ == "__main__":
    unittest.main()
