"""Direktebildet rett fra Home Assistant på båtnettet (#2953, ADR 393 og 396).

Appen henter bildet fra en kameraentitet her med WHEP mot `/api/nausto/camera/whep`, uten HAs
innlogging: endepunktet godtar bare en kortlivet tillatelse som Nausto har signert med Ed25519.
Broen får bare den offentlige nøkkelen i planen, så broens token er ikke nok til å lage en
tillatelse. Tilbudet går til HAs egen WebRTC for kameraentiteten (go2rtc), og svaret med
kandidatene går tilbake i ett svar. Tillatelsen til en ny økt binder tilbudet, og svaret signeres
med en nøkkel for økta, avledet av den lokale nøkkelen i planen, som appen får fra Nausto, så en som
står mellom dem på båtnettet, verken kan bytte tilbudet eller svaret. Ingen HA-token brukes, og
ingenting her når Nausto.
"""

import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from aiohttp import web
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PATH = "/api/nausto/camera/whep"
# Tillatelsen gjelder i 60 sekunder, og en økt som ikke er fornyet innen da, lukkes.
GRANT_SECONDS = 60
SESSIONS_PER_CAMERA = 4
SESSIONS_MAX = 8
# Utløpet kontrolleres så ofte mens en økt står, også når verken Nausto eller appen svarer.
SWEEP_SECONDS = 5
SDP_MAX_LENGTH = 24_000
# Svaret og kandidatene fra HAs WebRTC ventes på i høyst 1,2 sekunder, så svaret når appen innen
# fristen på 1,5 sekunder per adresse; etter svaret ventes det 0,25 sekunder på flere kandidater.
ANSWER_SECONDS = 1.2
QUIET_SECONDS = 0.25
CANDIDATES_MAX = 16
# Siden som får kalle endepunktet fra nettleseren; appen på iOS bruker ikke CORS.
ORIGINS = ("https://nausto.no",)

# Innholdet og Ed25519-signaturen (64 byte) i base64url.
GRANT = re.compile(r"([A-Za-z0-9_-]{20,800})\.([A-Za-z0-9_-]{86})")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
REGISTRY_ID = re.compile(r"[0-9a-f]{32}")
CANDIDATE = re.compile(r"candidate:[\x21-\x7e][\x20-\x7e]{0,500}")
OFFER_HASH = re.compile(r"[0-9a-f]{64}")
# Svarets signatur; nettleseren får lese den gjennom CORS.
SIGNATURE = "X-Nausto-Signature"


def b64url_decode(text: str) -> bytes | None:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        return None


def local_key(value) -> bytes | None:
    """Den lokale nøkkelen fra planen: 32 byte i base64url, ellers None."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        return None
    key = b64url_decode(value)
    return key if key is not None and len(key) == 32 else None


def grant_key(value) -> Ed25519PublicKey | None:
    """Nøkkelen fra planen som tillatelsene kontrolleres med: den offentlige Ed25519-nøkkelen
    Nausto signerer dem med, 32 byte i base64url, ellers None."""
    raw = local_key(value)
    if raw is None:
        return None
    try:
        return Ed25519PublicKey.from_public_bytes(raw)
    except ValueError:
        return None


@dataclass(frozen=True)
class Grant:
    boat: str
    camera: str
    entity: str
    session: str
    expires: int
    # SHA-256 av tilbudet, i tillatelsen til en ny økt; en fornyelse har det ikke.
    offer: str | None = None


def verify_grant(key: Ed25519PublicKey | None, value, now: float) -> Grant | None:
    """Tillatelsen når Ed25519-signaturen stemmer med nøkkelen fra planen, feltene holder, og den
    gjelder nå og ikke lenger enn 60 sekunder fram, ellers None."""
    found = GRANT.fullmatch(value) if isinstance(value, str) and key is not None else None
    if found is None:
        return None
    body, signature = found.groups()
    raw_signature = b64url_decode(signature)
    if raw_signature is None or len(raw_signature) != 64:
        return None
    try:
        key.verify(raw_signature, body.encode())
    except InvalidSignature:
        return None
    raw = b64url_decode(body)
    try:
        claims = json.loads(raw) if raw is not None else None
    except ValueError:
        return None
    fields = {"v", "b", "c", "e", "s", "x"}
    if not isinstance(claims, dict) or set(claims) - {"o"} != fields or claims["v"] != 1:
        return None
    boat, camera, entity, session, expires = (claims[k] for k in ("b", "c", "e", "s", "x"))
    offer = claims.get("o")
    if (not all(isinstance(v, str) and UUID.fullmatch(v) for v in (boat, camera, session))
            or not isinstance(entity, str) or not REGISTRY_ID.fullmatch(entity)
            or type(expires) is not int or not now < expires <= now + GRANT_SECONDS + 5
            or ("o" in claims and not (isinstance(offer, str) and OFFER_HASH.fullmatch(offer)))):
        return None
    return Grant(boat, camera, entity, session, expires, offer)


def answer_key(key: bytes, session: str) -> bytes:
    """Nøkkelen for økta: HMAC-SHA256 med den lokale nøkkelen over økta, som serveren gir appen."""
    return hmac.new(key, f"boat-camera/answer/{session}".encode(), hashlib.sha256).digest()


def answer_signature(key: bytes, session: str, answer: str) -> str:
    """Signaturen på SDP-svaret slik det sendes, heksadesimalt; appen kontrollerer den."""
    return hmac.new(answer_key(key, session), answer.encode(), hashlib.sha256).hexdigest()


def with_candidates(answer: str, candidates: list[str]) -> str:
    """Svaret med kandidatene fra HA satt inn, så appen får alt i ett svar uten trickle."""
    lines = [line for line in answer.replace("\r\n", "\n").split("\n") if line]
    lines = [line for line in lines if line != "a=end-of-candidates"]
    for candidate in candidates[:CANDIDATES_MAX]:
        lines.append("a=" + candidate)
    if candidates:
        lines.append("a=end-of-candidates")
    return "\r\n".join(lines) + "\r\n"


def candidate_text(message) -> str | None:
    candidate = getattr(getattr(message, "candidate", None), "candidate", None)
    return candidate if isinstance(candidate, str) and CANDIDATE.fullmatch(candidate) else None


def offer_sdp(text: str) -> bool:
    return (0 < len(text) <= SDP_MAX_LENGTH and text.startswith("v=0") and "m=video" in text
            and "\x00" not in text)


async def read_offer(request) -> bytes | None:
    """Hele kroppen, høyst `SDP_MAX_LENGTH` byte, ellers None. `read(n)` i aiohttp gir bare det som
    alt er mottatt, så et tilbud i flere TCP-segmenter leses til slutten."""
    body = b""
    while len(body) <= SDP_MAX_LENGTH:
        chunk = await request.content.read(SDP_MAX_LENGTH + 1 - len(body))
        if not chunk:
            return body
        body += chunk
    return None


@dataclass
class Session:
    camera: str
    # Registerets ID for kilden økta viser; bytter eieren kilde for kameraet, lukkes økta.
    entity: str
    entity_id: str
    ha_session: str
    expires: float
    close: object = field(repr=False, default=None)


class LocalCameras:
    """Øktene og det broen vet: nøklene og kameraene fra HA i siste plan (kamera-ID til registerets
    ID). En økt lukkes når tillatelsen ikke er fornyet, kameraet ikke lenger står i planen eller
    har fått en annen kilde, eller broen stopper. Utløpet har sin egen tidtaker, så en økt lukkes
    innen ett minutt også når planen ikke kommer og appen ikke sender noe mer (ADR 393)."""

    def __init__(self, hass, clock=time.monotonic, wall=time.time):
        self.hass = hass
        self.clock, self.wall = clock, wall
        # Den lokale nøkkelen signerer svaret; den offentlige nøkkelen kontrollerer tillatelsene.
        self.key: bytes | None = None
        self.grants: Ed25519PublicKey | None = None
        self.cameras: dict[str, str | None] = {}
        self.sessions: dict[str, Session] = {}
        self.timer: asyncio.TimerHandle | None = None

    def update(self, key: bytes | None, cameras: dict[str, str | None],
               grants: Ed25519PublicKey | None = None):
        self.key, self.grants, self.cameras = key, grants, dict(cameras)
        self.sweep()

    def watch(self):
        """Tidtakeren for utløpet, i HAs hendelsesløkke, så lenge en økt står."""
        if self.timer is None and self.sessions:
            self.timer = asyncio.get_running_loop().call_later(SWEEP_SECONDS, self.tick)

    def tick(self):
        self.timer = None
        self.sweep()
        self.watch()

    def grant(self, request) -> Grant | None:
        bearer = request.headers.get("Authorization", "")
        value = bearer[7:] if bearer[:7].lower() == "bearer " else None
        found = verify_grant(self.grants, value, self.wall())
        # Kameraet må stå i siste plan som et kamera fra HA; registerets ID står der bare når
        # planen har kilden, ellers gjelder den Nausto signerte.
        if found is None or found.camera not in self.cameras:
            return None
        known = self.cameras[found.camera]
        return found if known is None or known == found.entity else None

    def sweep(self):
        now = self.clock()
        for session_id, session in list(self.sessions.items()):
            # Har planen en annen kilde for kameraet, viser økta noe eieren har tatt bort.
            moved = self.cameras.get(session.camera) not in (None, session.entity)
            if session.expires <= now or session.camera not in self.cameras or moved:
                self.close(session_id)

    def close(self, session_id: str):
        session = self.sessions.pop(session_id, None)
        if session is not None and session.close is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001 - HA lukker økta selv når den feiler.
                pass

    def stop(self):
        self.key, self.grants, self.cameras = None, None, {}
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        for session_id in list(self.sessions):
            self.close(session_id)


def cors_headers(request, preflight: bool = False) -> dict:
    """CORS for sidene til Nausto, og privat nett for Chrome, som spør før en offentlig side får
    kalle en adresse på båtnettet."""
    origin = request.headers.get("Origin")
    if origin not in ORIGINS:
        return {}
    headers = {"Access-Control-Allow-Origin": origin,
               "Access-Control-Expose-Headers": f"Location, {SIGNATURE}", "Vary": "Origin"}
    if preflight:
        headers.update({
            "Access-Control-Allow-Methods": "POST, PUT, DELETE",
            "Access-Control-Allow-Headers": "Authorization, Content-Type",
            "Access-Control-Max-Age": "600",
        })
        if request.headers.get("Access-Control-Request-Private-Network") == "true":
            headers["Access-Control-Allow-Private-Network"] = "true"
    return headers


async def webrtc_answer(camera, sdp: str, session_id: str, clock=time.monotonic) -> str | None:
    """Gir tilbudet til HAs WebRTC for kameraet og venter i høyst 1,2 sekunder på svaret og
    kandidatene. None når HA ikke svarer med et svar."""
    messages: asyncio.Queue = asyncio.Queue()
    await camera.async_handle_async_webrtc_offer(sdp, session_id, messages.put_nowait)
    deadline = clock() + ANSWER_SECONDS
    answer, candidates = None, []
    while True:
        left = deadline - clock()
        if left <= 0:
            break
        try:
            message = await asyncio.wait_for(messages.get(), min(left, QUIET_SECONDS) if answer else left)
        except TimeoutError:
            if answer is not None:
                break
            continue
        kind = type(message).__name__
        if kind == "WebRTCAnswer" and isinstance(getattr(message, "answer", None), str):
            answer = message.answer
        elif kind == "WebRTCCandidate":
            text = candidate_text(message)
            if text is not None and len(candidates) < CANDIDATES_MAX:
                candidates.append(text)
        elif kind == "WebRTCError":
            return None
    return with_candidates(answer, candidates) if answer is not None and offer_sdp(answer) else None


DATA = "nausto_camera_local"


def active(hass) -> list:
    return list(hass.data.get(DATA, {}).values())


def register(hass, entry_id: str, local: "LocalCameras"):
    """Kameraene til én tilkobling. Rutene legges rett i HAs webserver én gang, siden HA ikke
    fjerner ruter: en `HomeAssistantView` får HAs CORS for de konfigurerte opprinnelsene, som tar
    forhåndsforespørselen selv og ikke slipper Nausto eller privat nett gjennom."""
    known = hass.data.setdefault(DATA, {})
    if not hass.data.get(DATA + "_routes"):

        async def preflight(request):
            return web.Response(status=204, headers=cors_headers(request, True))

        async def post(request):
            return await handle_post(hass, request, None)

        async def put(request):
            return handle_put(hass, request, request.match_info.get("session"))

        async def delete(request):
            return handle_delete(hass, request, request.match_info.get("session"))

        router = hass.http.app.router
        for method, path, handler in (("OPTIONS", PATH, preflight), ("POST", PATH, post),
                                      ("OPTIONS", PATH + "/{session}", preflight),
                                      ("PUT", PATH + "/{session}", put),
                                      ("DELETE", PATH + "/{session}", delete)):
            router.add_route(method, path, handler)
        hass.data[DATA + "_routes"] = True
    known[entry_id] = local


def unregister(hass, entry_id: str):
    local = hass.data.get(DATA, {}).pop(entry_id, None)
    if local is not None:
        local.stop()


def reply(request, status: int, text: str | None = None, **headers) -> web.Response:
    return web.Response(status=status, text=text, content_type="application/sdp" if text else None,
                        headers={**cors_headers(request), **headers})


def lease(local: "LocalCameras", grant: Grant) -> float:
    """Så lenge økta står uten ny tillatelse: aldri lenger enn tillatelsen gjelder."""
    return max(0.0, min(GRANT_SECONDS, grant.expires - local.wall()))


def granted(hass, request):
    for local in active(hass):
        local.sweep()
        found = local.grant(request)
        if found is not None:
            return local, found
    return None, None


def camera_entity(hass, registry: str):
    """Kameraentiteten med registerets ID, når den er aktiv og har WebRTC i HA, ellers None."""
    from homeassistant.components.camera import DATA_COMPONENT, StreamType
    from homeassistant.helpers import entity_registry

    entry = entity_registry.async_get(hass).async_get(registry)
    if entry is None or entry.id != registry or entry.domain != "camera" or entry.disabled_by is not None:
        return None
    component = hass.data.get(DATA_COMPONENT)
    camera = component.get_entity(entry.entity_id) if component is not None else None
    if camera is None:
        return None
    capabilities = camera.camera_capabilities
    # En egenskap i HA; som metode i en eldre utgave.
    if callable(capabilities):
        capabilities = capabilities()
    return camera if StreamType.WEB_RTC in getattr(capabilities, "frontend_stream_types", ()) else None


async def handle_post(hass, request, session=None):
    if session is not None:
        return reply(request, 405)
    if granted(hass, request)[1] is None:
        return reply(request, 401)
    if request.content_type != "application/sdp":
        return reply(request, 415)
    body = await read_offer(request)
    try:
        sdp = body.decode() if body is not None else ""
    except UnicodeDecodeError:
        return reply(request, 400)
    if not offer_sdp(sdp):
        return reply(request, 400)
    # Fra tillatelsen leses på nytt til økta er holdt av, venter ingenting, så tilbud som kommer
    # samtidig, ser hverandre: samme økt åpnes ikke to ganger, og grensene holder.
    local, grant = granted(hass, request)
    # Tillatelsen til en ny økt gjelder bare tilbudet appen laget, slik det kom fram.
    if (grant is None or grant.offer is None
            or not hmac.compare_digest(grant.offer, hashlib.sha256(body).hexdigest())):
        return reply(request, 401)
    key = local.key
    if grant.session in local.sessions:
        return reply(request, 409)
    open_here = [s for s in local.sessions.values() if s.camera == grant.camera]
    if len(open_here) >= SESSIONS_PER_CAMERA or sum(len(x.sessions) for x in active(hass)) >= SESSIONS_MAX:
        return reply(request, 429)
    camera = camera_entity(hass, grant.entity)
    if camera is None:
        return reply(request, 404)
    ha_session = uuid.uuid4().hex
    held = Session(grant.camera, grant.entity, camera.entity_id, ha_session,
                   local.clock() + lease(local, grant), lambda: camera.close_webrtc_session(ha_session))
    local.sessions[grant.session] = held
    local.watch()
    try:
        answer = await webrtc_answer(camera, sdp, ha_session, local.clock)
    except Exception:  # noqa: BLE001 - HA sier at kameraet ikke har WebRTC.
        answer = None
    if local.sessions.get(grant.session) is not held:
        # Lukket mens svaret ble ventet på: broen stoppet, eller kameraet gikk ut av planen.
        return reply(request, 502)
    if answer is None:
        local.close(grant.session)
        return reply(request, 502)
    return reply(request, 201, answer, Location=f"{PATH}/{grant.session}",
                 **{SIGNATURE: answer_signature(key, grant.session, answer)})


def handle_put(hass, request, session):
    local, grant = granted(hass, request)
    if grant is None or grant.session != session:
        return reply(request, 401)
    found = local.sessions.get(session)
    if found is None or found.camera != grant.camera:
        return reply(request, 404)
    if found.entity != grant.entity:
        # Eieren har byttet kilde for kameraet: økta med den gamle kilden fornyes ikke, men lukkes.
        local.close(session)
        return reply(request, 404)
    found.expires = local.clock() + lease(local, grant)
    return reply(request, 204)


def handle_delete(hass, request, session):
    local, grant = granted(hass, request)
    if grant is None or grant.session != session:
        return reply(request, 401)
    local.close(session)
    return reply(request, 204)


LOCAL_NAME = re.compile(r"(?=.{1,63}\.local$)[a-z0-9]([a-z0-9-]*[a-z0-9])?\.local")
# 10/8, 172.16/12, 192.168/16, fd00::/8 og fe80::/10; 192.168/16 står som tall, siden pakkekontrollen
# stopper private adresser i teksten.
NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", (0xC0A80000, 16), "fd00::/8", "fe80::/10"))
URLS_MAX = 2


def local_url(value) -> str | None:
    """HAs adresse på båtnettet slik Nausto tar imot den, ellers None: `http` eller `https`, et
    privat nett eller et `.local`-navn, uten pålogging, sti, spørring eller fragment."""
    if not isinstance(value, str) or len(value) > 200:
        return None
    try:
        url = urlsplit(value.strip())
        port = url.port
    except ValueError:
        return None
    host = (url.hostname or "").lower()
    if (url.scheme not in ("http", "https") or url.username is not None or url.password is not None
            or url.path not in ("", "/") or url.query or url.fragment or port == 0 or not host
            or "%" in host):
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        if not any(address in net for net in NETWORKS if net.version == address.version):
            return None
        host = f"[{address.compressed}]" if address.version == 6 else address.compressed
    elif not LOCAL_NAME.fullmatch(host):
        return None
    default = 80 if url.scheme == "http" else 443
    return f"{url.scheme}://{host}" + (f":{port}" if port is not None and port != default else "")


def local_urls(hass) -> list[str]:
    """Adressene appen kan prøve: HAs interne adresse og adressen HA selv har på nettet."""
    config = getattr(hass, "config", None)
    candidates = [getattr(config, "internal_url", None)]
    api = getattr(config, "api", None)
    if api is not None and getattr(api, "local_ip", None):
        host = f"[{api.local_ip}]" if ":" in api.local_ip else api.local_ip
        candidates.append(f"{'https' if api.use_ssl else 'http'}://{host}:{api.port}")
    found = []
    for candidate in candidates:
        url = local_url(candidate)
        if url is not None and url not in found:
            found.append(url)
    return found[:URLS_MAX]
