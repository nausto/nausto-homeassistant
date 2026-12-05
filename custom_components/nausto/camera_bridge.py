"""Kamerakilden i Home Assistant (#2953): samme broprotokoll som scripts/boat-camera-bridge.mjs.

Integrasjonen spør Naustos `boat-camera-bridge` hvilke kameraer som skal vises eller ta siste bilde
(ADR 391), sender direktebildet med HAs egen FFmpeg fra kameraentitetens strøm til Cloudflare Stream
(WHIP) og laster opp siste bilde fra HAs kamera-API. Med protokoll 3 (fra 0.14.0, #2976) holder den
ringbufferen for kameraene Nausto ber om, og setter sammen og laster opp klippet rundt en alarm
(ADR 392, `camera_clips.py`). Med planen melder den kameraentitetene HA har (registerets ID,
entitets-ID-en og navnet), så eieren kan legge dem til i appen (ADR 393). Kameraets adresse blir i
HA, og ingen HA-token brukes eller sendes. Bare broens nøkkel, kameralista, bildet og klippene går
til Nausto, og direktebildet til Stream.
"""

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import os
import re
import signal
import time
import unicodedata
from urllib.parse import urlsplit

import aiohttp

from homeassistant.helpers import entity_registry, issue_registry

from . import camera_clips, camera_local, const

PROTOCOL = 3
# Broens takt: uten visning, med visning og etter en feil. En nøkkel Nausto har avvist, spørres
# sjeldnere, siden bare en ny fil fra Nausto hjelper.
IDLE_POLL_SECONDS = 3
VIEWING_POLL_SECONDS = 4
RETRY_POLL_SECONDS = 8
REJECTED_POLL_SECONDS = 60
PLAN_TIMEOUT_SECONDS = 8
UPLOAD_TIMEOUT_SECONDS = 15
STILL_TIMEOUT_SECONDS = 20
CHECK_TIMEOUT_SECONDS = 5
# Strømmen fra kameraentiteten; en integrasjon som ikke svarer, stopper ikke resten av broen.
SOURCE_TIMEOUT_SECONDS = 10
STOP_SECONDS = 1.5
# Grensene serveren har for siste bilde (`boat-camera-contract.ts`); prøven sammenligner dem.
STILL_MAX_BYTES = 1024 * 1024
STILL_MAX_SIDE = 4096
# Bildet fra HA før det kodes om, og svaret med planen.
IMAGE_MAX_BYTES = 16 * 1024 * 1024
PLAN_MAX_BYTES = 256 * 1024
CONFIG_MAX_BYTES = 8192
STREAMS_MAX = 8
ASKED_MAX = 256
ADDRESS_MAX_LENGTH = 2048
# Tilbudet: høyst 32 kameraentiteter med navn på høyst 80 tegn, som serveren godtar. Det sendes når
# det endres og ellers hvert tiende minutt, så Nausto ser at lista fortsatt gjelder.
OFFER_MAX = 32
NAME_MAX_LENGTH = 80
OFFER_SECONDS = 600
# Valgene i oppsettet; nøkkelen og Stream-inngangene står privat i profilen, ikke i config entry.
OPTIONS = ("cameras", "camera_key")
PROBLEMS = ("token", "whip", "source", "stream")

TOKEN = re.compile(r"nausto_camera_[0-9a-f]{64}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
STREAM = re.compile(r"[a-f0-9]{32}")
REGISTRY_ID = re.compile(r"[0-9a-f]{32}")
ENTITY_ID = re.compile(r"camera\.[a-z0-9_]{1,200}")
# Kilden til et kamera eieren har lagt til fra tilbudet: registerets ID for kameraentiteten.
HA_SOURCE = re.compile(r"homeassistant:([0-9a-f]{32})")
WHIP_HOST = re.compile(r"customer-[a-z0-9]{8,40}\.cloudflarestream\.com")
WHIP_PATH = re.compile(r"/[a-zA-Z0-9_-]{32,200}/webRTC/publish")
MUXER_WHIP = re.compile(r"^\s*E\s+whip\s", re.MULTILINE)
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def whip_url(value) -> str | None:
    """WHIP-adressen til en Stream-inngang med samme regel som broen, ellers None."""
    if not isinstance(value, str) or len(value) > ADDRESS_MAX_LENGTH:
        return None
    try:
        url = urlsplit(value)
        host = url.hostname
    except ValueError:
        return None
    if (url.scheme.lower() != "https" or host is None or url.netloc.lower() != host or
            not WHIP_HOST.fullmatch(host) or not WHIP_PATH.fullmatch(url.path) or url.query or url.fragment):
        return None
    return f"https://{host}{url.path}"


def bridge_settings(text) -> tuple[str, dict[str, str]]:
    """Nøkkelen alene, eller hele den private fila fra Nausto med nøkkelen og Stream-inngangene.

    Fila fra piloten har én inngang som `stream` og `whip`. Adressen og vertene i fila brukes ikke:
    integrasjonen sender bare til Naustos faste adresse og tar kameraet fra HA."""
    if not isinstance(text, str) or len(text) > CONFIG_MAX_BYTES:
        raise ValueError("invalid_camera_bridge")
    value = text.strip()
    if TOKEN.fullmatch(value):
        return value, {}
    try:
        data = json.loads(value)
    except ValueError:
        raise ValueError("invalid_camera_bridge") from None
    if not isinstance(data, dict) or not isinstance(data.get("token"), str) or not TOKEN.fullmatch(data["token"]):
        raise ValueError("invalid_camera_bridge")
    if "streams" in data:
        if "stream" in data or "whip" in data or not isinstance(data["streams"], dict):
            raise ValueError("invalid_camera_bridge")
        listed = list(data["streams"].items())
    else:
        listed = [(data.get("stream"), data.get("whip"))]
    if not 1 <= len(listed) <= STREAMS_MAX:
        raise ValueError("invalid_camera_bridge")
    streams = {}
    for stream, whip in listed:
        url = whip_url(whip)
        if not isinstance(stream, str) or not STREAM.fullmatch(stream) or url is None:
            raise ValueError("invalid_camera_bridge")
        streams[stream] = url
    return data["token"], streams


def camera_key(token: str, streams: dict[str, str]) -> str:
    """Avtrykket i valgene, så HA laster integrasjonen på nytt når nøkkelen eller fila byttes."""
    return hashlib.sha256(json.dumps([token, streams], sort_keys=True).encode()).hexdigest()[:16]


def bindings(options) -> dict[str, str]:
    """Nausto-kameraet og registerets ID for kameraentiteten i HA, fra valgene."""
    chosen = options.get("cameras") if hasattr(options, "get") else None
    if not isinstance(chosen, dict) or len(chosen) > STREAMS_MAX:
        return {}
    return {camera: registry for camera, registry in chosen.items()
            if isinstance(camera, str) and UUID.fullmatch(camera) and isinstance(registry, str) and registry}


def kept(options) -> dict:
    """Kameravalgene som skal stå når sensorvalgene eller paringen lagres på nytt."""
    return {key: options[key] for key in OPTIONS if key in options}


def plan_cameras(value) -> list[str]:
    """Kameraene med RTSP-adresse båten har i Nausto, i samme rekkefølge som i appen, høyst åtte.
    Et kamera eieren har lagt til fra HA, er alt knyttet til sin kameraentitet og velges ikke her,
    også når planen er uten kilden, som den er når kameraet verken viser eller skal ta et bilde."""
    cameras = value.get("cameras") if isinstance(value, dict) and value.get("protocol") == PROTOCOL else None
    found = []
    for camera in cameras if isinstance(cameras, list) else []:
        if isinstance(camera, dict) and isinstance(camera.get("id"), str) and UUID.fullmatch(camera["id"]):
            if camera["id"] not in found and camera.get("kind") != "homeassistant":
                found.append(camera["id"])
    return found[:STREAMS_MAX]


def local_cameras(value) -> dict[str, str | None]:
    """Kameraene fra HA i planen, som en tillatelse til direktebildet på båtnettet kan gjelde:
    kamera-ID-en med registerets ID når planen har kilden, ellers None."""
    cameras = value.get("cameras") if isinstance(value, dict) and value.get("protocol") == PROTOCOL else None
    found = {}
    for camera in (cameras if isinstance(cameras, list) else [])[:STREAMS_MAX * 4]:
        if (isinstance(camera, dict) and camera.get("kind") == "homeassistant"
                and isinstance(camera.get("id"), str) and UUID.fullmatch(camera["id"])):
            found[camera["id"]] = ha_registry(camera)
    return found


def ha_registry(camera: dict) -> str | None:
    """Registerets ID når kameraet er lagt til fra tilbudet (slaget `homeassistant`), ellers None."""
    address = camera.get("address")
    found = HA_SOURCE.fullmatch(address) if camera.get("kind") == "homeassistant" and isinstance(address, str) else None
    return found.group(1) if found else None


def offer_name(value, entity_id: str) -> str:
    """Navnet slik serveren godtar det: uten kontrolltegn, trimmet og høyst 80 tegn (UTF-16 som i
    serverfunksjonen), ellers entitets-ID-en uten `camera.`."""
    text = value if isinstance(value, str) else ""
    text = "".join(" " if unicodedata.category(char) == "Cc" else char for char in text)
    text = " ".join(text.split()).strip("\ufeff").strip()
    while len(text.encode("utf-16-le")) > NAME_MAX_LENGTH * 2:
        text = text[:-1].rstrip()
    return text or entity_id.split(".", 1)[1][:NAME_MAX_LENGTH]


def camera_offer(entries, name) -> tuple:
    """Kameraentitetene som kan legges til i Nausto: aktive kameraer i registeret med registerets
    ID og entitets-ID-en, sortert og høyst 32. `name` gir navnet HA viser for en entitets-ID."""
    found = {}
    for entry in entries:
        entity_id = getattr(entry, "entity_id", None)
        registry = getattr(entry, "id", None)
        if (getattr(entry, "domain", None) != "camera" or getattr(entry, "disabled_by", None) is not None or
                not isinstance(entity_id, str) or not ENTITY_ID.fullmatch(entity_id) or
                not isinstance(registry, str) or not REGISTRY_ID.fullmatch(registry)):
            continue
        found[entity_id] = (registry, entity_id, offer_name(name(entity_id), entity_id))
    return tuple(found[key] for key in sorted(found)[:OFFER_MAX])


@dataclass(frozen=True)
class Plan:
    # Nausto-kameraet med registerets ID og WHIP-adressen.
    live: dict
    # Nausto-kameraet, forespørselen og registerets ID.
    stills: tuple = ()
    # Direktebildet er bedt om, men ingen WHIP-adresse er kjent for inngangen.
    missing_stream: bool = False
    # Nausto-kameraet og registerets ID for kameraene med ringbuffer, høyst åtte.
    buffers: dict = field(default_factory=dict)
    # Nausto-kameraet, forespørselen og tidsrommet på HAs klokke (ms), for klippene Nausto ber om.
    clips: tuple = ()


def bridge_plan(value, chosen: dict[str, str], streams: dict[str, str], offset: float = 0) -> Plan:
    """Hva integrasjonen skal gjøre etter svaret fra Nausto. Et kamera eieren har lagt til fra
    tilbudet, kjennes på registerets ID i kilden; et kamera med RTSP-adresse må være knyttet til en
    kameraentitet her, og adressen Nausto har for det, brukes aldri. WHIP-adressen tas fra kamerafila,
    og fra planen bare for et kamera fra HA, og bare på Stream-vertene (ADR 393). Ringbufferen og
    klippene gjelder de samme kameraene, med tidsrommet flyttet til HAs klokke (`offset` er hvor mye
    den går etter serverens)."""
    live, stills, missing, buffers, clips = {}, [], False, {}, []
    cameras = value.get("cameras") if isinstance(value, dict) and value.get("protocol") == PROTOCOL else None
    for camera in (cameras if isinstance(cameras, list) else [])[:STREAMS_MAX * 4]:
        if not isinstance(camera, dict) or not isinstance(camera.get("id"), str) or not UUID.fullmatch(camera["id"]):
            continue
        from_ha = ha_registry(camera)
        registry = from_ha or (chosen.get(camera["id"]) if camera.get("kind") != "homeassistant" else None)
        if registry is None:
            continue
        if camera.get("live") is True:
            stream = camera.get("stream")
            whip = streams.get(stream) if isinstance(stream, str) and STREAM.fullmatch(stream) else None
            if whip is None and from_ha is not None:
                whip = whip_url(camera.get("whip"))
            if whip is None:
                missing = True
            else:
                live[camera["id"]] = (registry, whip)
        still = camera.get("still")
        if isinstance(still, str) and UUID.fullmatch(still):
            stills.append((camera["id"], still, registry))
        if camera.get("buffer") is True and len(buffers) < STREAMS_MAX:
            buffers[camera["id"]] = registry
            clips.extend((camera["id"], *clip) for clip in camera_clips.plan_clips(camera.get("clips"), offset))
    return Plan(live, tuple(stills), missing, buffers, tuple(clips))


def rtsp_address(value) -> str | None:
    """Strømmen fra kameraentiteten, bare RTSP og RTSPS som broen."""
    if not isinstance(value, str) or len(value) > ADDRESS_MAX_LENGTH or not re.match(r"rtsps?://", value, re.IGNORECASE):
        return None
    if re.search(r"[\s\x00-\x1f\x7f]", value):
        return None
    return value


def rtsp_input(address: str) -> list[str]:
    return ["-hide_banner", "-nostdin", "-loglevel", "quiet", "-protocol_whitelist", "tcp,tls,rtp,rtsp,rtsps",
            "-rtsp_transport", "tcp", "-allowed_media_types", "video", "-timeout", "5000000", "-f", "rtsp",
            "-i", address, "-map", "0:v:0", "-an"]


def buffer_args(address: str, directory: str) -> list[str]:
    """Ringbufferen fra kameraentitetens strøm, som broens (`camera_clips.segment_args`)."""
    return [*rtsp_input(address), *camera_clips.segment_args(directory)]


def ffmpeg_args(address: str, whip: str) -> list[str]:
    """Broens argumenter: libx264 baseline 3.1 i høyst 720p15 til Stream med WHIP."""
    return [*rtsp_input(address), "-vf", "scale=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2,fps=15",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "baseline", "-level:v", "3.1", "-preset", "veryfast",
            "-tune", "zerolatency", "-bf", "0", "-g", "30", "-b:v", "900k", "-maxrate", "1M", "-bufsize", "1M",
            "-f", "whip", whip]


def still_args() -> list[str]:
    """Bildet fra HA på standard inn, ut som én JPEG uten metadata og høyst 1280 × 720 som broens."""
    return ["-hide_banner", "-nostdin", "-loglevel", "quiet", "-i", "pipe:0", "-frames:v", "1",
            "-vf", "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-pix_fmt", "yuvj420p", "-flags:v", "+bitexact", "-q:v", "4", "-f", "mjpeg", "pipe:1"]


def has_whip(muxers: str) -> bool:
    return bool(MUXER_WHIP.search(muxers))


# Segmentene serveren godtar i en JPEG (`image-info.ts`): DHT, DQT, DRI, APP0 og APP2, og én
# SOF0–SOF2. Exif, XMP, kommentarer og alt annet avvises der og sendes derfor ikke herfra.
JPEG_SEGMENTS = {0xc4, 0xdb, 0xdd, 0xe0, 0xe2}
JPEG_FRAMES = {0xc0, 0xc1, 0xc2}


def jpeg_info(data: bytes) -> tuple[int, int] | None:
    """Bredde og høyde for en JPEG uten metadata etter serverens regler, ellers None."""
    size = len(data)
    if size < 4 or data[0] != 0xff or data[1] != 0xd8 or data[-2] != 0xff or data[-1] != 0xd9:
        return None
    width = height = 0
    scanned = False
    at = 2
    while True:
        if at >= size or data[at] != 0xff:
            return None
        marker = data[at + 1] if at + 1 < size else -1
        if marker == 0xd9:
            return (width, height) if at == size - 2 and scanned else None
        if at + 4 > size - 2:
            return None
        length = data[at + 2] * 256 + data[at + 3]
        if length < 2 or at + 2 + length > size - 2:
            return None
        if marker == 0xda:
            if width == 0:
                return None
            scanned = True
            at = _scan_end(data, at + 2 + length)
            continue
        if marker in JPEG_FRAMES:
            if width > 0 or length < 8:
                return None
            height = data[at + 5] * 256 + data[at + 6]
            width = data[at + 7] * 256 + data[at + 8]
            if width < 1 or height < 1:
                return None
        elif marker not in JPEG_SEGMENTS:
            return None
        at += 2 + length


def _scan_end(data: bytes, start: int) -> int:
    at = start
    while True:
        found = data.find(b"\xff", at)
        if found < 0 or found + 1 >= len(data):
            return len(data)
        marker = data[found + 1]
        if marker == 0x00 or 0xd0 <= marker <= 0xd7:
            at = found + 2
        elif marker == 0xff:
            at = found + 1
        else:
            return found


async def _read(response, limit: int) -> bytes | None:
    chunks, length = [], 0
    while chunk := await response.content.read(8192):
        length += len(chunk)
        if length > limit:
            response.close()
            return None
        chunks.append(chunk)
    return b"".join(chunks)


class CameraClient:
    """Bare broens nøkkel går til Nausto, og bare til den faste adressen eller loopback i prøver."""

    def __init__(self, session, token: str, endpoint: str | None = None):
        self.session, self.token = session, token
        self.endpoint = endpoint or const.CAMERA_ENDPOINT
        url = urlsplit(self.endpoint)
        local = url.scheme == "http" and url.hostname in LOOPBACK
        if (url.username or url.password or url.query or url.fragment or url.path != const.CAMERA_PATH or
                not (url.scheme == "https" or local)):
            raise ValueError("invalid_camera_endpoint")
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise ValueError("invalid_camera_bridge")

    def headers(self, **extra) -> dict:
        return {"Authorization": "Bearer " + self.token, **extra}

    async def plan(self, offer: tuple | None = None, local: list[str] | None = None) -> tuple[int, dict | None]:
        """Status og planen; 503 for nettfeil, og ingen plan for et svar utenfor protokollen. Med
        `offer` meldes kameraentitetene HA har, med registerets ID, entitets-ID-en og navnet, og med
        `local` adressene til HA på båtnettet, som gir den lokale nøkkelen i svaret (ADR 393)."""
        body = {"protocol": PROTOCOL}
        if offer is not None:
            body["offer"] = [{"entity": registry, "entity_id": entity_id, "name": name}
                             for registry, entity_id, name in offer]
        if local is not None:
            body["local"] = list(local)
        try:
            async with self.session.post(
                self.endpoint, data=json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(),
                headers=self.headers(**{"Content-Type": "application/json"}),
                allow_redirects=False, timeout=aiohttp.ClientTimeout(total=PLAN_TIMEOUT_SECONDS),
            ) as response:
                body = await _read(response, PLAN_MAX_BYTES)
                if response.status != 200 or body is None:
                    return response.status, None
                data = json.loads(body)
                return 200, data if isinstance(data, dict) and data.get("protocol") == PROTOCOL else None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, UnicodeDecodeError):
            return 503, None

    async def upload(self, camera: str, request: str, jpeg: bytes) -> int:
        """Siste bilde som broens `PUT`; 204 når Nausto har tatt imot det."""
        try:
            async with self.session.put(
                self.endpoint, data=jpeg,
                headers=self.headers(**{"Content-Type": "image/jpeg", "X-Nausto-Camera": camera,
                                        "X-Nausto-Still": request}),
                allow_redirects=False, timeout=aiohttp.ClientTimeout(total=UPLOAD_TIMEOUT_SECONDS),
            ) as response:
                await _read(response, 4096)
                return response.status
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return 503

    async def upload_clip(self, camera: str, request: str, mp4: bytes) -> int:
        """Klippet som broens `PUT` med `X-Nausto-Clip`; 204 når Nausto har tatt imot det, 0 uten svar."""
        try:
            async with self.session.put(
                self.endpoint, data=mp4,
                headers=self.headers(**{"Content-Type": "video/mp4", "X-Nausto-Camera": camera,
                                        "X-Nausto-Clip": request}),
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=camera_clips.CLIP_UPLOAD_TIMEOUT_SECONDS),
            ) as response:
                await _read(response, 4096)
                return response.status
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return 0


class HaCameras:
    """HAs kamera-API inne i HA, uten token."""

    def __init__(self, hass):
        self.hass = hass

    async def image(self, entity_id: str):
        from homeassistant.components import camera
        return await camera.async_get_image(self.hass, entity_id, timeout=10)

    async def stream_source(self, entity_id: str):
        from homeassistant.components import camera
        return await camera.async_get_stream_source(self.hass, entity_id)

    def name(self, entity_id: str):
        state = self.hass.states.get(entity_id)
        return state.attributes.get("friendly_name") if state is not None else None


def ffmpeg_binary(hass) -> str:
    """FFmpeg som HA selv bruker; HA-bildet har den, og uten oppsett heter den `ffmpeg`."""
    try:
        from homeassistant.components.ffmpeg import get_ffmpeg_manager
        return get_ffmpeg_manager(hass).binary
    except Exception:
        return "ffmpeg"


def clear_problems(hass, entry_id: str):
    for reason in PROBLEMS:
        issue_registry.async_delete_issue(hass, const.DOMAIN, f"camera_{reason}_{entry_id}")


async def kill(process):
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()


async def stop_process(process):
    """Som broen: SIGINT, så FFmpeg avslutter WHIP-økta, og kill etter halvannet sekund. Blir
    stoppingen avbrutt, som når integrasjonen lastes om, drepes prosessen med en gang."""
    if process.returncode is not None:
        return
    try:
        process.send_signal(signal.SIGINT)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), STOP_SECONDS)
    except asyncio.TimeoutError:
        await kill(process)
    except asyncio.CancelledError:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        raise


@dataclass
class Publisher:
    process: object
    registry: str
    whip: str


@dataclass
class Buffer:
    # FFmpeg som skriver segmentene, eller None når kameraet ikke kunne startes.
    process: object
    registry: str
    started: float
    # Står uten buffer til dette tidspunktet (monoton tid) etter et segment over grensen.
    held: float | None = None

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.returncode is None


class CameraBridge:
    def __init__(self, hass, entry, client: CameraClient, chosen: dict[str, str], streams: dict[str, str], *,
                 cameras=None, spawn=None, binary: str | None = None, blocking=None):
        self.hass, self.entry, self.client = hass, entry, client
        self.chosen, self.streams = dict(chosen), dict(streams)
        self.cameras = cameras or HaCameras(hass)
        self.spawn = spawn or asyncio.create_subprocess_exec
        self.binary = binary
        self.publishers: dict[str, Publisher] = {}
        self.capturing: dict[str, asyncio.Task] = {}
        self.asked: dict[str, None] = {}
        self.unavailable: set[str] = set()
        self.problems: set[str] = set()
        self.whip: bool | None = None
        self.task = None
        self.stopped = False
        self.state = "starting"
        # Tilbudet og adressene som sist ble tatt imot, og når (monoton tid).
        self.offered, self.offered_at = None, 0.0
        self.clock = time.monotonic
        # Direktebildet rett fra HA på båtnettet: nøkkelen fra planen og øktene (ADR 393).
        self.local = camera_local.LocalCameras(hass)
        # Ringbufferen og klippene (ADR 392): skriverne per kamera, kameraene siste plan ba om,
        # klippene som venter og den private mappa. Segmentnavnene er HAs klokke i sekunder, så
        # tidsrommene regnes på veggklokka (`wall`, ms). Filene håndteres i HAs tråd for blokkerende
        # kall (`blocking`).
        self.buffers: dict[str, Buffer] = {}
        # Skriverne som startes i bakgrunnen, så en kameraentitet som ikke svarer, ikke holder planen.
        self.starting: dict[str, asyncio.Task] = {}
        self.root_lock = asyncio.Lock()
        self.wanted: dict[str, str] = {}
        self.book = camera_clips.ClipBook()
        self.root: str | None = None
        self.wall = lambda: time.time() * 1000
        self.blocking = blocking or (lambda func, *args: hass.async_add_executor_job(func, *args))
        self.guard_task = None
        self.delivering = None
        self.counters = {"live_started": 0, "live_failed": 0, "stills_sent": 0, "stills_failed": 0,
                         "buffers_started": 0, "buffers_held": 0, "clips_sent": 0, "clips_failed": 0}

    def ffmpeg(self) -> str:
        if self.binary is None:
            self.binary = ffmpeg_binary(self.hass)
        return self.binary

    def problem(self, reason: str, active: bool):
        """Et reparasjonsvarsel i HA per grunn, uten kamera, adresse eller nøkkel."""
        if active == (reason in self.problems):
            return
        identifier = f"camera_{reason}_{self.entry.entry_id}"
        if active:
            self.problems.add(reason)
            issue_registry.async_create_issue(self.hass, const.DOMAIN, identifier, is_fixable=False,
                                              severity=issue_registry.IssueSeverity.WARNING,
                                              translation_key=f"camera_{reason}")
        else:
            self.problems.discard(reason)
            issue_registry.async_delete_issue(self.hass, const.DOMAIN, identifier)

    def offer(self) -> tuple:
        registry = entity_registry.async_get(self.hass)
        return camera_offer(list(registry.entities.values()), self.cameras.name)

    def entity_id(self, registry: str) -> str | None:
        entry = entity_registry.async_get(self.hass).async_get(registry)
        if entry is None or entry.id != registry or entry.domain != "camera" or entry.disabled_by is not None:
            return None
        return entry.entity_id

    def missing(self, camera: str, active: bool):
        if active:
            self.unavailable.add(camera)
        else:
            self.unavailable.discard(camera)
        self.problem("source", bool(self.unavailable))

    async def whip_supported(self) -> bool:
        """Om HAs FFmpeg kan sende WHIP (HA 2026.7 eller nyere); spurt én gang."""
        if self.whip is None:
            process = None
            try:
                process = await self.spawn(self.ffmpeg(), "-hide_banner", "-muxers", stdin=asyncio.subprocess.DEVNULL,
                                           stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                output, _ = await asyncio.wait_for(process.communicate(), CHECK_TIMEOUT_SECONDS)
                self.whip = process.returncode == 0 and has_whip(output.decode("utf-8", "replace"))
            except (OSError, ValueError, asyncio.TimeoutError):
                if process is not None:
                    await kill(process)
                self.whip = False
        self.problem("whip", not self.whip)
        return self.whip

    async def run(self):
        self.guard_task = self.entry.async_create_background_task(self.hass, self.guarding(), "nausto-camera-buffer")
        try:
            await self.whip_supported()
            while not self.stopped:
                delay = await self.step()
                if self.stopped:
                    break
                await asyncio.sleep(delay)
        finally:
            # Stopper løkka uventet, går verken direktebildet eller bufferen videre uten plan.
            await self.stop_publishers()
            await self.halt_buffers()

    async def guarding(self):
        """Bufferen holdes innenfor grensene hvert sekund, uavhengig av planen."""
        while not self.stopped:
            await asyncio.sleep(camera_clips.BUFFER_CHECK_SECONDS)
            try:
                await self.guard()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    async def step(self) -> float:
        offer = (self.offer(), tuple(camera_local.local_urls(self.hass)))
        due = offer != self.offered or self.clock() - self.offered_at >= OFFER_SECONDS
        sent = self.wall()
        status, value = await self.client.plan(offer[0] if due else None, list(offer[1]) if due else None)
        if self.stopped:
            return 0
        if due and (value is not None or status == 400):
            # Et tilbud Nausto ikke godtok, sendes ikke igjen før det endres eller tiden har gått.
            self.offered, self.offered_at = offer, self.clock()
        if value is not None:
            # Nøklene kommer bare med tilbudet; ellers gjelder de fra forrige.
            key, grants = ((camera_local.local_key(value.get("local_key")),
                            camera_local.grant_key(value.get("grant_key")))
                           if due else (self.local.key, self.local.grants))
            self.local.update(key, local_cameras(value), grants)
        if status == 401:
            # Uten gyldig nøkkel sendes ingenting, som broen, og ingen økt på båtnettet står eller
            # ringbuffer går.
            self.state, plan, delay = "unauthorized", Plan({}), REJECTED_POLL_SECONDS
            self.local.update(None, {})
            self.problem("token", True)
        elif value is None:
            # Uten kontakt med Nausto holdes ringbufferen som før, så tilbakeblikket finnes når
            # kontakten kommer tilbake.
            self.state, plan, delay = "unreachable", Plan({}, buffers=self.wanted), RETRY_POLL_SECONDS
        else:
            self.problem("token", False)
            offset = camera_clips.clock_offset(value.get("now"), sent, self.wall())
            plan = bridge_plan(value, self.chosen, self.streams, offset)
            self.state = "viewing" if plan.live else "buffering" if plan.buffers else "idle"
            delay = VIEWING_POLL_SECONDS if plan.live else IDLE_POLL_SECONDS
            self.problem("stream", plan.missing_stream)
        await self.apply(plan)
        return delay

    async def apply(self, plan: Plan):
        for camera, publisher in list(self.publishers.items()):
            if publisher.process.returncode is not None:
                # FFmpeg har stoppet; neste plan starter den igjen om visningen fortsatt er bedt om.
                del self.publishers[camera]
        for camera, publisher in list(self.publishers.items()):
            # En kameraentitet som er deaktivert eller fjernet i HA, stopper direktebildet selv om
            # Nausto fortsatt ber om det, siden FFmpeg leser strømmen direkte.
            if plan.live.get(camera) == (publisher.registry, publisher.whip) and self.entity_id(publisher.registry):
                continue
            # Prosessen står registrert til den er stoppet, så `stop()` rydder den om stoppingen avbrytes.
            await stop_process(publisher.process)
            if self.publishers.get(camera) is publisher:
                del self.publishers[camera]
        for camera, (registry, whip) in plan.live.items():
            if camera not in self.publishers and not self.stopped:
                await self.publish(camera, registry, whip)
        # Hver forespørsel om et bilde prøves én gang; Nausto ber om et nytt etter fem minutter.
        for camera, request, registry in plan.stills:
            if request in self.asked or camera in self.capturing or self.stopped:
                continue
            self.asked[request] = None
            if len(self.asked) > ASKED_MAX:
                del self.asked[next(iter(self.asked))]
            task = self.entry.async_create_background_task(
                self.hass, self.still(camera, request, registry), "nausto-camera-still")
            self.capturing[camera] = task
            task.add_done_callback(lambda done, camera=camera: self.capturing.pop(camera, None)
                                   if self.capturing.get(camera) is done else None)
        self.wanted = dict(plan.buffers)
        await self.keep_buffers(self.wanted)
        self.book.note(plan.clips)
        self.book.forget(self.wanted)
        if self.book.waiting and not self.stopped and (self.delivering is None or self.delivering.done()):
            self.delivering = self.entry.async_create_background_task(
                self.hass, self.deliver_clip(), "nausto-camera-clip")

    async def source(self, entity_id: str | None) -> str | None:
        """RTSP-strømmen til kameraentiteten fra HA, eller None; adressen logges aldri."""
        if entity_id is None:
            return None
        try:
            return rtsp_address(await asyncio.wait_for(self.cameras.stream_source(entity_id), SOURCE_TIMEOUT_SECONDS))
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    async def keep_buffers(self, wanted: dict[str, str]):
        """Starter og stopper ringbufferen per kamera etter planen; et kamera som har stoppet, eller
        som ikke kunne startes, prøves igjen tidligst etter ti sekunder, og etter fem minutter når det
        sendte et segment over grensen. En kameraentitet som er deaktivert eller fjernet, stopper.
        Skriverne startes i bakgrunnen, siden HA kan bruke ti sekunder på å svare om strømmen."""
        for camera, buffer in list(self.buffers.items()):
            same = wanted.get(camera) == buffer.registry and self.entity_id(buffer.registry) is not None
            rest = buffer.held if buffer.held is not None else buffer.started + camera_clips.BUFFER_RESTART_SECONDS
            if same and (buffer.running or self.clock() < rest):
                continue
            del self.buffers[camera]
            if camera not in wanted and camera not in self.publishers:
                # Et kamera uten buffer og uten visning har ingen strøm som mangler.
                self.missing(camera, False)
            if buffer.process is not None:
                await stop_process(buffer.process)
        for camera, registry in wanted.items():
            if camera in self.buffers or camera in self.starting or self.stopped:
                continue
            task = self.entry.async_create_background_task(
                self.hass, self.start_buffer(camera, registry), "nausto-camera-buffer-start")
            self.starting[camera] = task
            task.add_done_callback(lambda done, camera=camera: self.starting.pop(camera, None)
                                   if self.starting.get(camera) is done else None)

    async def start_buffer(self, camera: str, registry: str):
        """Starter skriveren for kameraet og fører den, også når den ikke kunne startes, så neste
        forsøk venter. Ber planen ikke om bufferen lenger når strømmen eller prosessen er klar, føres
        ingenting."""
        address = await self.source(self.entity_id(registry))
        if self.stopped or self.wanted.get(camera) != registry:
            return
        self.missing(camera, address is None)
        process = None
        if address is not None:
            try:
                async with self.root_lock:
                    if self.root is None:
                        self.root = await self.blocking(camera_clips.make_root)
                    root = self.root
                directory = os.path.join(root, camera)
                try:
                    await self.blocking(camera_clips.make_directory, directory)
                except FileNotFoundError:
                    # Mappa til bufferen er borte; neste forsøk lager en ny.
                    if self.root == root:
                        self.root = None
                    raise
                # Adressen går bare til FFmpeg i HA, som prosessargument; den logges ikke.
                process = await self.spawn(self.ffmpeg(), *buffer_args(address, directory),
                                           stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                                           stderr=asyncio.subprocess.DEVNULL)
                self.counters["buffers_started"] += 1
            except (OSError, ValueError):
                process = None
        if self.stopped or self.wanted.get(camera) != registry:
            if process is not None:
                await stop_process(process)
            return
        self.buffers[camera] = Buffer(process, registry, self.clock())

    async def guard(self):
        """En skriver med et segment over grensen stoppes med en gang, segmentet slettes, og kameraet
        står uten buffer en stund; så slettes det som er for gammelt. Det som kan ligge i bufferen, er
        da grensene og om lag ett sekund av strømmen."""
        if self.root is None:
            return
        for camera, buffer in list(self.buffers.items()):
            if not buffer.running or buffer.held is not None:
                continue
            directory = os.path.join(self.root, camera)
            segments = await self.blocking(camera_clips.segments_in, directory)
            if not camera_clips.segment_over_limit(segments):
                continue
            buffer.held = self.clock() + camera_clips.BUFFER_HELD_SECONDS
            self.counters["buffers_held"] += 1
            await kill(buffer.process)
            await self.blocking(camera_clips.remove, os.path.join(directory, segments[-1].name))
        # Et kamera planen ber om, står med mappa også mens skriveren startes eller venter.
        writing = {camera: False for camera in self.wanted}
        writing.update({camera: buffer.running for camera, buffer in self.buffers.items()})
        await self.blocking(camera_clips.prune, self.root, writing, self.book.spans(), self.wall())

    async def deliver_clip(self):
        """Setter sammen og laster opp det første klippet som er klart, høyst ett om gangen. Et klipp
        uten segmenter, som Nausto har avgjort, eller som har passert fristen, er avgjort; ellers
        prøves det igjen etter et halvt minutt."""
        now, root = self.wall(), self.root
        for clip in sorted(self.book.waiting.values(), key=lambda item: item.end):
            if now > clip.give_up:
                self.book.settle(clip.request)
                self.counters["clips_failed"] += 1
                continue
            if now < clip.retry or now < clip.end:
                continue
            directory = os.path.join(root, clip.camera) if root else None
            segments = await self.blocking(camera_clips.segments_in, directory) if directory else []
            if not camera_clips.clip_ready(segments, clip.start, clip.end, now):
                continue
            buffer = self.buffers.get(clip.camera)
            names = camera_clips.clip_segments(segments, clip.start, clip.end, buffer is not None and buffer.running)
            if not names:
                self.book.settle(clip.request)
                self.counters["clips_failed"] += 1
                continue
            clip.busy = True
            try:
                mp4 = await self.join_clip(root, clip.camera, clip.request, names)
                status = await self.client.upload_clip(clip.camera, clip.request, mp4) if mp4 else 0
                if status == 401:
                    self.problem("token", True)
                if camera_clips.clip_settled(status):
                    self.book.settle(clip.request)
                    self.counters["clips_sent" if status == 204 else "clips_failed"] += 1
                else:
                    clip.retry = self.wall() + camera_clips.CLIP_RETRY_MS
            finally:
                clip.busy = False
            return

    async def join_clip(self, root: str, camera: str, request: str, names: list[str]) -> bytes | None:
        """Klippet som én MP4 av segmentene i mappa bufferen hadde da klippet ble valgt; None når
        FFmpeg feiler eller fila er for stor."""
        listing = os.path.join(root, camera, f"{request}.txt")
        out = os.path.join(root, f"{request}.mp4")
        try:
            await self.blocking(camera_clips.write_private, listing, camera_clips.concat_list(names))
            process = await self.spawn(self.ffmpeg(), *camera_clips.clip_args(listing, out),
                                       stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                                       stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(process.wait(), camera_clips.CLIP_JOIN_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                await kill(process)
                return None
            except asyncio.CancelledError:
                await kill(process)
                raise
            return await self.blocking(camera_clips.read_clip, out) if process.returncode == 0 else None
        except (OSError, ValueError):
            return None
        finally:
            await self.blocking(camera_clips.remove, listing, out)

    async def publish(self, camera: str, registry: str, whip: str):
        address = await self.source(self.entity_id(registry))
        if address is None:
            self.counters["live_failed"] += 1
            self.missing(camera, True)
            return
        self.missing(camera, False)
        if not await self.whip_supported():
            self.counters["live_failed"] += 1
            return
        try:
            # Adressen går bare til FFmpeg i HA, som prosessargument; den logges ikke.
            process = await self.spawn(self.ffmpeg(), *ffmpeg_args(address, whip), stdin=asyncio.subprocess.DEVNULL,
                                       stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        except (OSError, ValueError):
            self.counters["live_failed"] += 1
            return
        self.publishers[camera] = Publisher(process, registry, whip)
        self.counters["live_started"] += 1

    async def encode(self, content: bytes) -> bytes | None:
        try:
            process = await self.spawn(self.ffmpeg(), *still_args(), stdin=asyncio.subprocess.PIPE,
                                       stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        except (OSError, ValueError):
            return None
        try:
            output, _ = await asyncio.wait_for(process.communicate(content), STILL_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            await kill(process)
            return None
        except asyncio.CancelledError:
            await kill(process)
            raise
        return output if process.returncode == 0 and output and len(output) <= STILL_MAX_BYTES else None

    async def still(self, camera: str, request: str, registry: str):
        sent = False
        try:
            entity_id = self.entity_id(registry)
            self.missing(camera, entity_id is None)
            if entity_id is not None:
                image = await self.cameras.image(entity_id)
                content = getattr(image, "content", None)
                if isinstance(content, (bytes, bytearray)) and 0 < len(content) <= IMAGE_MAX_BYTES:
                    jpeg = await self.encode(bytes(content))
                    size = jpeg_info(jpeg) if jpeg else None
                    if size is not None and max(size) <= STILL_MAX_SIDE and len(jpeg) <= STILL_MAX_BYTES:
                        status = await self.client.upload(camera, request, jpeg)
                        sent = 200 <= status < 300
                        if status == 401:
                            self.problem("token", True)
        except asyncio.CancelledError:
            raise
        except Exception:
            sent = False
        self.counters["stills_sent" if sent else "stills_failed"] += 1

    async def stop_publishers(self):
        publishers = list(self.publishers.values())
        self.publishers.clear()
        await asyncio.gather(*(stop_process(publisher.process) for publisher in publishers), return_exceptions=True)

    async def halt_buffers(self):
        """Kontrollen, leveringen og starten av skriverne avbrytes, og bufferen slettes."""
        tasks = [task for task in (self.guard_task, self.delivering, *self.starting.values())
                 if task is not None and task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.stop_buffers()

    async def stop_buffers(self):
        """Skriverne stoppes, og bufferen og klippene som venter, slettes."""
        buffers = [buffer.process for buffer in self.buffers.values() if buffer.process is not None]
        self.buffers.clear()
        self.book = camera_clips.ClipBook()
        await asyncio.gather(*(stop_process(process) for process in buffers), return_exceptions=True)
        root, self.root = self.root, None
        if root is not None:
            await self.blocking(camera_clips.remove_tree, root)

    async def stop(self):
        self.stopped = True
        # Øktene på båtnettet lukkes, og endepunktet godtar ingen tillatelse etter avslutning.
        self.local.stop()
        tasks = [task for task in (self.task, *self.capturing.values()) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.stop_publishers()
        await self.halt_buffers()

    def status(self) -> dict:
        """Diagnostikken: tilstand og tellere, aldri kamera-ID, adresse, nøkkel eller WHIP-adresse."""
        return {"cameras": len(self.chosen), "stream_inputs": len(self.streams), "state": self.state,
                "offered": len(self.offered[0]) if self.offered else 0,
                "local_addresses": len(self.offered[1]) if self.offered else 0,
                "local_sessions": len(self.local.sessions),
                "whip_supported": self.whip, "streaming": len(self.publishers),
                "buffering": sum(1 for buffer in self.buffers.values() if buffer.running),
                "clips_waiting": len(self.book.waiting), "problems": sorted(self.problems), **self.counters}
