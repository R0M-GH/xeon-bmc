"""Web Push: alerts that reach the installed dashboard app (PWA) even when it's closed.

Standard Web Push: the browser gives the page a subscription (a push-service address plus
the device's public keys); the dashboard sends each message to that address, encrypted
for the device (RFC 8291, aes128gcm) and signed with the dashboard's own key (VAPID,
RFC 8292). The push service (Apple, Google, Mozilla or Microsoft, per browser) delivers it
and can't read it. On an iPhone this needs iOS 16.4+ and the dashboard added to the Home
Screen.

The crypto comes from python3-cryptography, which Ubuntu installs by default (it's on the
Jetson); without it alerts are simply off. Nothing here is a password: the VAPID key only
lets this dashboard send to devices that subscribed to it.

Files in the state directory (systemd StateDirectory, only the service can read them):
  vapid.pem    this dashboard's signing key, made on first start
  push.json    the devices that turned alerts on
"""

import base64
import hashlib
import http.client
import json
import os
import queue
import struct
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    HAVE_CRYPTO = True
except ImportError:  # pragma: no cover - depends on the machine
    HAVE_CRYPTO = False

# Where browsers' subscriptions point. Anything else is refused, so the dashboard can't be
# talked into POSTing to an arbitrary address.
PUSH_HOSTS = ("web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com",
              "push.services.mozilla.com")
PUSH_HOST_SUFFIXES = (".notify.windows.com", ".push.apple.com")
MAX_DEVICES = 10
MAX_ENDPOINT = 1024
MAX_PAYLOAD = 3000  # well under one 4096-byte record
RECORD_SIZE = 4096
TTL_S = 24 * 3600  # undelivered alerts older than a day aren't worth showing
JWT_LIFETIME_S = 12 * 3600  # Apple refuses more than 24 h
SEND_TIMEOUT_S = 10


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(text):
    if not isinstance(text, str) or len(text) > 256:
        raise ValueError("bad base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def endpoint_allowed(url):
    """Only https URLs on a known push service, on the default port, no user/password."""
    if not isinstance(url, str) or len(url) > MAX_ENDPOINT:
        return False
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https" or u.username or u.password or port not in (None, 443) or not host:
        return False
    return host in PUSH_HOSTS or host.endswith(PUSH_HOST_SUFFIXES)


def clean_subscription(sub):
    """A browser's PushSubscription.toJSON() -> {"endpoint", "p256dh", "auth"}; ValueError if odd."""
    if not isinstance(sub, dict) or not isinstance(sub.get("keys"), dict):
        raise ValueError("expected a push subscription")
    endpoint, keys = sub.get("endpoint"), sub["keys"]
    if not endpoint_allowed(endpoint):
        raise ValueError("that push service isn't one this dashboard sends to")
    p256dh, auth = b64u_decode(keys.get("p256dh")), b64u_decode(keys.get("auth"))
    if len(p256dh) != 65 or p256dh[0] != 4 or len(auth) != 16:
        raise ValueError("bad subscription keys")
    if HAVE_CRYPTO:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)  # on the curve, or ValueError
    return {"endpoint": endpoint, "p256dh": keys["p256dh"], "auth": keys["auth"]}


# --------------------------------------------------------------------------
# RFC 8291 message encryption and RFC 8292 VAPID
# --------------------------------------------------------------------------
def _hkdf(salt, info, length, ikm):
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def _raw_public(key):
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def encrypt(plaintext, p256dh, auth, salt=None, server_key=None):
    """One aes128gcm record for the device whose keys are p256dh / auth (base64url).
    salt and server_key are for the RFC's test vector; normally both are fresh."""
    ua_public, auth_secret = b64u_decode(p256dh), b64u_decode(auth)
    if len(plaintext) > RECORD_SIZE - 17:
        raise ValueError("message too long")
    server_key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_public = _raw_public(server_key)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    shared = server_key.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf(auth_secret, b"WebPush: info\x00" + ua_public + as_public, 32, shared)
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, b"Content-Encoding: aes128gcm\x00", 16, ikm)
    nonce = _hkdf(salt, b"Content-Encoding: nonce\x00", 12, ikm)
    body = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)  # 0x02: the last record
    return salt + struct.pack("!I", RECORD_SIZE) + bytes([len(as_public)]) + as_public + body


class Vapid:
    """The dashboard's P-256 signing key, which push services use to know who's sending."""

    def __init__(self, key):
        self.key = key
        self.public_b64 = b64u(_raw_public(key))

    @classmethod
    def load_or_create(cls, path):
        try:
            with open(path, "rb") as f:
                return cls(serialization.load_pem_private_key(f.read(), password=None))
        except FileNotFoundError:
            pass
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        _write_private(path, pem)  # whole or not at all: a crash can't leave an empty key
        return cls(key)

    def authorization(self, endpoint, contact, now=None):
        """The Authorization header for one request: vapid t=<ES256 JWT>, k=<public key>."""
        u = urlsplit(endpoint)
        claims = {"aud": f"{u.scheme}://{u.hostname}",  # the push service's origin, never with :443
                  "exp": int(time.time() if now is None else now) + JWT_LIFETIME_S, "sub": contact}
        signing_input = (b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode()) + "."
                         + b64u(json.dumps(claims, separators=(",", ":")).encode()))
        r, s = decode_dss_signature(self.key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
        jwt = signing_input + "." + b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return f"vapid t={jwt}, k={self.public_b64}"


# --------------------------------------------------------------------------
# Devices and sending
# --------------------------------------------------------------------------
def _write_private(path, data):
    """Atomically replace path with data, mode 0600, synced to disk."""
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def endpoint_id(endpoint):
    """What the page may see of a device: enough to recognise its own, nothing to send with."""
    return hashlib.sha256(endpoint.encode()).hexdigest()

class Devices:
    """The subscriptions, in push.json (atomic writes, 0600)."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
            self._subs = [s for s in loaded if isinstance(s, dict) and endpoint_allowed(s.get("endpoint"))
                          and isinstance(s.get("p256dh"), str) and isinstance(s.get("auth"), str)]
        except (OSError, ValueError, TypeError):
            self._subs = []

    def all(self):
        with self._lock:
            return list(self._subs)

    def _save(self, subs):
        _write_private(self.path, json.dumps(subs).encode())
        self._subs = subs

    def add(self, sub, label=""):
        """-> (ok, message). The same endpoint again just updates its keys."""
        clean = {**clean_subscription(sub), "label": str(label or "")[:60], "added": int(time.time())}
        with self._lock:
            others = [s for s in self._subs if s["endpoint"] != clean["endpoint"]]
            if len(others) >= MAX_DEVICES:
                return False, f"at most {MAX_DEVICES} devices; turn alerts off on one first"
            self._save(others + [clean])
        return True, "Alerts are on for this device"

    def remove(self, endpoint):
        with self._lock:
            kept = [s for s in self._subs if s["endpoint"] != endpoint]
            if len(kept) != len(self._subs):
                self._save(kept)
                return True
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):  # a push service never redirects; don't follow anyone
        return None


class Pusher:
    """Sends alerts in a background thread so a slow push service never holds up the page."""

    def __init__(self, state_dir, contact, opener=None):
        self.contact = contact
        self.vapid = Vapid.load_or_create(os.path.join(state_dir, "vapid.pem"))
        self.devices = Devices(os.path.join(state_dir, "push.json"))
        self._open = opener or urllib.request.build_opener(_NoRedirect).open
        self._queue = queue.Queue(maxsize=50)
        threading.Thread(target=self._worker, daemon=True).start()

    def status(self):
        return {"enabled": True, "key": self.vapid.public_b64,
                "devices": [{"id": endpoint_id(s["endpoint"]), "label": s.get("label", "")} for s in self.devices.all()]}

    @staticmethod
    def payload(title, body, tag="", url="./", urgency="normal"):
        msg = {"title": str(title)[:120], "body": str(body)[:600], "tag": str(tag)[:60], "url": url,
               "urgency": urgency, "t": int(time.time())}
        data = json.dumps(msg).encode()
        return data if len(data) <= MAX_PAYLOAD else json.dumps({**msg, "body": ""}).encode()

    def notify(self, title, body, tag="", url="./", urgency="normal"):
        """Queue an alert for every device. Never blocks; drops it if the queue is full."""
        try:
            self._queue.put_nowait((self.payload(title, body, tag, url, urgency), urgency))
        except queue.Full:
            print("push: queue full, alert dropped", flush=True)

    def send_now(self, data, urgency="normal", endpoint=None):
        """Send to every device (or one) right away. -> (sent, failed)."""
        sent = failed = 0
        for sub in self.devices.all():
            if endpoint and sub["endpoint"] != endpoint:
                continue
            if self._send_one(sub, data, urgency):
                sent += 1
            else:
                failed += 1
        return sent, failed

    def _send_one(self, sub, data, urgency):
        host = urlsplit(sub["endpoint"]).hostname
        try:
            req = urllib.request.Request(sub["endpoint"], method="POST",
                                         data=encrypt(data, sub["p256dh"], sub["auth"]), headers={
                                             "TTL": str(TTL_S), "Urgency": urgency, "Content-Encoding": "aes128gcm",
                                             "Content-Type": "application/octet-stream",
                                             "Authorization": self.vapid.authorization(sub["endpoint"], self.contact)})
            with self._open(req, timeout=SEND_TIMEOUT_S) as r:
                return 200 <= r.status < 300
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):  # the device unsubscribed or the app was removed
                self.devices.remove(sub["endpoint"])
                print(f"push: {host} says that device is gone; removed it", flush=True)
            else:
                print(f"push: {host} refused ({e.code})", flush=True)
        except (OSError, ValueError, http.client.HTTPException) as e:
            print(f"push: couldn't reach {host}: {type(e).__name__}", flush=True)
        except Exception as e:  # never let one odd device stop the others or the worker
            print(f"push: sending to {host} failed: {type(e).__name__}", flush=True)
        return False

    def _worker(self):
        while True:
            data, urgency = self._queue.get()
            try:
                self.send_now(data, urgency)
            except Exception as e:  # the worker must outlive any one batch
                print(f"push: batch failed: {type(e).__name__}", flush=True)
