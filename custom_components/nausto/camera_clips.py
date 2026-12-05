"""Klippene rundt alarmene (#2976, ADR 392): ringbufferen og klippene som i scripts/boat-camera-bridge.mjs.

Integrasjonen holder en ringbuffer for kameraene Nausto ber om: videosporet fra kameraentitetens
strøm uten omkoding og uten lyd, i segmenter på 2 s med starttiden i navnet, i minnet (`/dev/shm`)
når det har plass, ellers i mappa for midlertidige filer. Det som er eldre enn om lag 96 s, slettes
fortløpende. Når Nausto ber om et klipp, settes segmentene i tidsrommet sammen til én MP4 og lastes
opp; ingenting fra bufferen forlater HA uten en alarm. Reglene her er de samme som i broen, og
TypeScript-prøven holder dem mot den. Filfunksjonene nederst kjøres i HAs tråd for blokkerende kall.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import os
import re
import shutil
import stat
import tempfile
import threading
import time

# Ringbufferen: segmenter på 2 s med starttiden i navnet, som holdes i om lag 96 s.
SEGMENT_SECONDS = 2
SEGMENT_FILE = re.compile(r"(\d{10})\.ts")
BUFFER_KEEP_MS = 96_000
# Mest et kamera kan ha i bufferen, også med klipp som venter; de eldste segmentene går først.
BUFFER_MAX_BYTES = 96 * 1024 * 1024
# Et kamera som har stoppet (for eksempel uten nett), startes igjen tidligst etter så lang tid.
BUFFER_RESTART_SECONDS = 10
# Så ofte bufferen sjekkes og det som er for gammelt, slettes.
BUFFER_CHECK_SECONDS = 1
# Et kamera som har sendt et for stort segment, startes igjen tidligst etter så lang tid.
BUFFER_HELD_SECONDS = 300
# Minnet brukes når det har så mye ledig; ellers den vanlige mappa for midlertidige filer.
BUFFER_SPACE_MIN = 256 * 1024 * 1024
# Bufferens mappe. En mappe ingen tilkobling her bruker, og som ingen har skrevet i på så lenge, er
# etter en integrasjon som stoppet uten å rydde (strømbrudd eller krasj), og slettes.
ROOT_PREFIX = "nausto-camera-"
ROOT_STALE_SECONDS = 600
# Klippene: høyst tre minutter og 32 MiB, som serveren, og høyst åtte som venter per kamera.
CLIP_MAX_MS = 180_000
CLIP_MAX_BYTES = 32 * 1024 * 1024
# Det største segmentet som skrives før skriveren stoppes: et større segment kan ikke stå i et klipp,
# og et kamera med svært høy bitrate eller lange GOP-er skal ikke fylle minnet.
SEGMENT_MAX_BYTES = CLIP_MAX_BYTES
CLIPS_PER_CAMERA = 8
CLIPS_MAX = 32
SETTLED_MAX = 256
# Kommer det ikke et segment etter tidsrommet (kameraet har stoppet), settes klippet sammen likevel.
CLIP_WAIT_MS = 12_000
CLIP_RETRY_MS = 30_000
# Serveren tar imot klippet til 30 minutter etter tidsrommet; integrasjonen gir opp litt før.
CLIP_GIVE_UP_MS = 25 * 60_000
CLIP_JOIN_TIMEOUT_SECONDS = 60
CLIP_UPLOAD_TIMEOUT_SECONDS = 180
# Svarene på opplastingen som avgjør klippet, så det ikke sendes igjen.
CLIP_SETTLED = (204, 400, 401, 410, 413)

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass(frozen=True)
class Segment:
    name: str
    start: int
    size: int


def segment_args(directory: str) -> list[str]:
    """Videosporet uten omkoding i segmenter på 2 s, delt ved klokkeslett, med sekundet segmentet
    begynte i navnet. Delingen ved klokkeslett gir høyst ett nytt segment per intervall, så to
    segmenter får aldri samme navn, heller ikke når et kamera sender i rykk."""
    return ["-c:v", "copy", "-f", "segment", "-segment_time", str(SEGMENT_SECONDS), "-segment_atclocktime", "1",
            "-segment_format", "mpegts", "-strftime", "1", os.path.join(directory, "%s.ts")]


def buffer_segments(entries) -> list[Segment]:
    """Segmentene i bufferen etter starttiden, med størrelsen; andre filer telles ikke."""
    found = []
    for name, size in entries:
        match = SEGMENT_FILE.fullmatch(name) if isinstance(name, str) else None
        if match:
            found.append(Segment(name, int(match.group(1)) * 1000, size))
    return sorted(found, key=lambda segment: segment.start)


def _finished(segments: list[Segment], writing: bool) -> list[tuple[Segment, int]]:
    """Segmentene med slutten: et segment varer til det neste begynner. Det siste skrives fortsatt
    når bufferen går (`writing`), og er da ikke med."""
    done = segments[:-1] if writing else segments
    return [(segment, segments[index + 1].start if index + 1 < len(segments)
             else segment.start + SEGMENT_SECONDS * 1000) for index, segment in enumerate(done)]


def clip_ready(segments: list[Segment], start: float, end: float, now: float) -> bool:
    """Om klippet kan settes sammen: et segment har begynt etter tidsrommet, så segmentet med
    slutten er ferdig, eller kameraet har ikke sendt noe nytt på en stund."""
    return any(segment.start >= end for segment in segments) or now >= end + CLIP_WAIT_MS


def clip_segments(segments: list[Segment], start: float, end: float, writing: bool = True,
                  max_bytes: int = CLIP_MAX_BYTES) -> list[str]:
    """Segmentene som dekker klippets tidsrom. Blir de større enn `max_bytes`, tas segmenter bort fra
    den enden som ligger lengst fra midten av tidsrommet, der alarmen er."""
    picked = [(segment, until) for segment, until in _finished(segments, writing)
              if segment.start < end and until > start]
    middle = (start + end) / 2
    total = sum(segment.size for segment, _ in picked)
    while total > max_bytes and picked:
        first, last_end = picked[0][0], picked[-1][1]
        dropped = picked.pop(0) if middle - first.start >= last_end - middle else picked.pop()
        total -= dropped[0].size
    return [segment.name for segment, _ in picked]


def stale_segments(segments: list[Segment], clips, now: float, writing: bool = True,
                   max_bytes: int = BUFFER_MAX_BYTES) -> list[str]:
    """Segmentene som kan slettes: de som sluttet for mer enn om lag 96 s siden og ikke hører til et
    klipp som venter (`clips`, tidsrom), og de eldste så lenge bufferen er over grensen. Segmentet
    som skrives, står."""
    def kept(segment: Segment, until: int) -> bool:
        return until > now - BUFFER_KEEP_MS or any(segment.start < end and until > start for start, end in clips)

    total = sum(segment.size for segment in segments)
    stale = []
    for segment, until in _finished(segments, writing):
        if kept(segment, until) and total <= max_bytes:
            continue
        stale.append(segment.name)
        total -= segment.size
    return stale


def segment_over_limit(segments: list[Segment], writing: bool = True, max_bytes: int = SEGMENT_MAX_BYTES) -> bool:
    """Om skriveren må stoppes: segmentet den skriver, er større enn et klipp kan være. Det kan ikke
    slettes av `stale_segments`, så uten grensen kunne en strøm uten nøkkelbilder fylle minnet."""
    return writing and bool(segments) and segments[-1].size > max_bytes


def concat_list(names) -> str:
    """Lista FFmpeg setter sammen klippet etter, med navnene i samme mappe som lista."""
    return "".join(f"file '{name}'\n" for name in names)


def clip_args(listing: str, out: str) -> list[str]:
    """Klippet som én MP4 uten omkoding, med `moov` først, så det kan spilles mens det lastes."""
    return ["-hide_banner", "-nostdin", "-loglevel", "quiet", "-protocol_whitelist", "file", "-f", "concat",
            "-safe", "1", "-i", listing, "-map", "0:v:0", "-c", "copy", "-movflags", "+faststart", "-f", "mp4",
            "-y", out]


def buffer_base(space_of=None) -> str:
    """Mappa bufferen skrives til: minnet når det har plass, ellers mappa for midlertidige filer."""
    def free(path):
        info = os.statvfs(path)
        return info.f_bavail * info.f_frsize

    try:
        if (space_of or free)("/dev/shm") >= BUFFER_SPACE_MIN:
            return "/dev/shm"
    except OSError:
        pass
    return tempfile.gettempdir()


def iso_ms(value) -> float | None:
    """Et tidspunkt fra serveren (ISO 8601 med sone) i ms siden 1970, ellers None."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        return None
    if found.tzinfo is None:
        return None
    return (found - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds() * 1000


def clock_offset(now, sent: float, received: float) -> float:
    """Hvor mye HAs klokke går etter serverens, i ms, regnet fra midt i spørsmålet; 0 uten svar."""
    server = iso_ms(now)
    return server - (sent + received) / 2 if server is not None else 0


def plan_clips(items, offset: float) -> list[tuple[str, float, float]]:
    """Klippene Nausto ber om for et kamera: forespørselen og tidsrommet på HAs klokke."""
    clips = []
    for item in items[:CLIPS_PER_CAMERA] if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("request"), str) or not UUID.fullmatch(item["request"]):
            continue
        start, end = iso_ms(item.get("from")), iso_ms(item.get("to"))
        if start is None or end is None or end <= start or end - start > CLIP_MAX_MS:
            continue
        clips.append((item["request"], start - offset, end - offset))
    return clips


def clip_settled(status: int) -> bool:
    return status in CLIP_SETTLED


@dataclass
class Clip:
    camera: str
    request: str
    start: float
    end: float
    give_up: float
    retry: float = 0
    busy: bool = False


class ClipBook:
    """Klippene som venter (etter forespørselen), og de som er avgjort, så et klipp Nausto har avvist
    eller integrasjonen har gitt opp, ikke tas inn igjen fra neste plan."""

    def __init__(self):
        self.waiting: dict[str, Clip] = {}
        self.settled: dict[str, None] = {}

    def note(self, planned):
        """Tar inn klippene fra planen; et klipp som ikke er under arbeid, får tidsrommet Nausto har nå."""
        for camera, request, start, end in planned:
            if request in self.settled:
                continue
            known = self.waiting.get(request)
            give_up = end + CLIP_GIVE_UP_MS
            if known is not None and not known.busy:
                known.start, known.end, known.give_up = start, end, give_up
            elif known is None and len(self.waiting) < CLIPS_MAX:
                self.waiting[request] = Clip(camera, request, start, end, give_up)

    def settle(self, request: str):
        """Et klipp som er sendt, avvist eller gitt opp, glemmes og tas ikke inn igjen."""
        self.waiting.pop(request, None)
        self.settled[request] = None
        if len(self.settled) > SETTLED_MAX:
            del self.settled[next(iter(self.settled))]

    def forget(self, buffers):
        """Klippene fra et kamera bufferen ikke skal holdes for lenger, som når Vakt slås av for et
        kamera med «Bare når Vakt er på», glemmes, så bufferen slettes med en gang; Nausto tar ikke
        imot dem. Et klipp under arbeid gjør seg ferdig og får svaret fra Nausto."""
        for clip in list(self.waiting.values()):
            if not clip.busy and clip.camera not in buffers:
                self.settle(clip.request)

    def spans(self) -> dict[str, list[tuple[float, float]]]:
        """Tidsrommene som venter, per kamera, som opprydningen holder segmentene for."""
        found: dict[str, list[tuple[float, float]]] = {}
        for clip in self.waiting.values():
            found.setdefault(clip.camera, []).append((clip.start, clip.end))
        return found


# Filene, kjørt i HAs tråd for blokkerende kall (`hass.async_add_executor_job`).

# Mappene tilkoblingene i denne HA-en bruker nå; opprydningen etter et krasj rører dem ikke.
_roots: set[str] = set()
_roots_lock = threading.Lock()


def _newest(path: str) -> float:
    """Siste skriving i mappa eller i kameramappene i den, som får et nytt segment hvert 2. s."""
    newest = os.lstat(path).st_mtime
    with os.scandir(path) as entries:
        for entry in entries:
            try:
                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
            except OSError:
                pass
    return newest


def sweep_roots(bases=None, now: float | None = None):
    """Sletter bufferen etter en integrasjon som stoppet uten å rydde: en mappe med bufferens navn,
    eid av HA, som ingen tilkobling her bruker og som ingen har skrevet i på ti minutter."""
    now = time.time() if now is None else now
    for base in bases or sorted({"/dev/shm", tempfile.gettempdir()}):
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for name in names:
            path = os.path.join(base, name)
            if not name.startswith(ROOT_PREFIX) or path in _roots:
                continue
            try:
                info = os.lstat(path)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                    continue
                if now - _newest(path) < ROOT_STALE_SECONDS:
                    continue
            except OSError:
                continue
            shutil.rmtree(path, ignore_errors=True)


def make_root() -> str:
    """En privat mappe (modus 700) for bufferen, etter at bufferen fra et krasj er slettet; FFmpeg
    tolker `%` i stien, så den kan ikke ha det."""
    with _roots_lock:
        sweep_roots()
        root = tempfile.mkdtemp(prefix=ROOT_PREFIX, dir=buffer_base())
        if "%" in root:
            shutil.rmtree(root, ignore_errors=True)
            raise OSError("camera_buffer_path")
        _roots.add(root)
    return root


def make_directory(path: str):
    """Mappa til et kamera, privat; finnes ikke bufferens mappe lenger, feiler den
    (`FileNotFoundError`), så en ny lages."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass


def segments_in(directory: str) -> list[Segment]:
    """Segmentene i mappa til et kamera, med størrelsen; tom når mappa mangler."""
    try:
        names = [name for name in os.listdir(directory) if SEGMENT_FILE.fullmatch(name)]
    except OSError:
        return []
    entries = []
    for name in names:
        try:
            entries.append((name, os.stat(os.path.join(directory, name)).st_size))
        except OSError:
            entries.append((name, 0))
    return buffer_segments(entries)


def remove(*paths: str):
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass


def remove_tree(path: str):
    shutil.rmtree(path, ignore_errors=True)
    with _roots_lock:
        _roots.discard(path)


def prune(root: str, writing: dict[str, bool], spans: dict[str, list[tuple[float, float]]], now: float):
    """Sletter segmentene som er for gamle, og mappa til et kamera uten buffer og uten klipp som
    venter. `writing` har kameraene med buffer og om skriveren går."""
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if not UUID.fullmatch(name):
            continue
        directory = os.path.join(root, name)
        waiting = spans.get(name, [])
        if name not in writing and not waiting:
            shutil.rmtree(directory, ignore_errors=True)
            continue
        for stale in stale_segments(segments_in(directory), waiting, now, writing.get(name, False)):
            remove(os.path.join(directory, stale))


def write_private(path: str, text: str):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(text)


def read_clip(path: str) -> bytes | None:
    """Klippet når det er mellom 1 byte og grensen serveren har, ellers None."""
    try:
        if not 0 < os.path.getsize(path) <= CLIP_MAX_BYTES:
            return None
        with open(path, "rb") as file:
            data = file.read(CLIP_MAX_BYTES + 1)
    except OSError:
        return None
    return data if 0 < len(data) <= CLIP_MAX_BYTES else None
