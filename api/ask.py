"""
Biluppgifter API-assistent – Vercel serverless function
Håller Anthropic API-nyckeln säkert på servern via miljövariabeln ANTHROPIC_API_KEY.

Enkel publik variant: enkelfråga in, ett svar ut. Ingen inloggning, ingen
chatthistorik. Kunskapskällorna är desamma som i api-assistant — huvudspeccen
plus Wheels-modulen — men allt runt omkring är avskalat.
"""

from http.server import BaseHTTPRequestHandler
from concurrent.futures import ThreadPoolExecutor
import json
import re
import time
import os
import urllib.error
import urllib.request

# ── Huvudspec ──────────────────────────────────────────────────────────────
# API-version väljs i sidan (v1/v2/v3) och skickas som apiVersion.
API_VERSIONS = (1, 2, 3)
DEFAULT_API_VERSION = 3


def parse_api_version(value) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return DEFAULT_API_VERSION
    return v if v in API_VERSIONS else DEFAULT_API_VERSION


def docs_urls(version: int) -> list:
    return [
        f"https://data.biluppgifter.se/openapi/v{version}.json",
        f"http://data.biluppgifter.se/openapi/v{version}.json",
    ]

# ── Wheels-modulen (extern leverantör — namnet ska INTE läcka) ─────────────
# Speccen kommer från en underleverantör. Vi paketerar den som "Biluppgifter
# Wheels API" och tvättar bort leverantörens namn, domäner och portal-länkar
# innan modellen ser den. Källadressen loggas aldrig mot klienten.
WHEELS_SPEC_URL = "https://api.xevato.se/swagger.php"

SPEC_TTL_SECONDS = 600
SPEC_FETCH_TIMEOUT = 10

# ── Tidsgränser för Claude-anropet ─────────────────────────────────────────
# Svaret streamas från Anthropic, så tidsgränsen per läsning gäller tystnad
# mellan bitarna, inte hela svaret. Långa svar (Nyfiket + v3 + referenser)
# tar ofta över 40 s och föll tidigare på "The read operation timed out".
# Totalgränsen ligger under vercel.json:s maxDuration (300 s) så att vi hinner
# svara med eget felmeddelande i stället för att kapas av plattformen.
ANTHROPIC_READ_TIMEOUT = int(os.environ.get("ANTHROPIC_READ_TIMEOUT", "60"))
ANTHROPIC_TOTAL_TIMEOUT = int(os.environ.get("ANTHROPIC_TOTAL_TIMEOUT", "270"))

# Vi kapar INTE längre speccerna. Den gamla teckengränsen tog bort de svenska
# schemana som ligger sist i filen, vilket var huvudorsaken till hallucinerade
# fältnamn. Prompt caching håller kostnaden nere i stället.
SPEC_WARN_CHARS = 600_000

# Module-level cache – lever under warm starts på samma instans
_docs_caches: dict = {}  # version -> {"data", "ts", "source"}
_wheels_cache: dict = {"data": None, "ts": 0.0}

# ── Lätt skördeskydd ───────────────────────────────────────────────────────
QUESTION_MAX_CHARS = 2000
RATE_LIMIT_WINDOW = 60      # sekunder
RATE_LIMIT_MAX = 10         # anrop per IP och fönster

_rate_buckets: dict = {}    # ip -> [timestamps]


# ══════════════════════════════════════════════════════════════════════════
#  Spec-hämtning
# ══════════════════════════════════════════════════════════════════════════

def _get(url: str, timeout: int = SPEC_FETCH_TIMEOUT) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; BiluppgifterBot/1.0)",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_docs(version: int) -> dict:
    """Hämtar huvudspeccen som RÅ JSON-text.

    Tidigare byggdes JSON:en om till en kondenserad textsammanfattning. Den
    tappade requestBody, required-listor, enums, $ref-upplösning och hela
    response-schemat — samtidigt som prompten beordrade modellen att belägga
    varje fält mot dokumentationen. Underlaget fanns helt enkelt inte där.
    Nu skickas speccen som den är, precis som i api-assistant.
    """
    now = time.time()
    _docs_cache = _docs_caches.setdefault(version, {"data": None, "ts": 0.0, "source": None})
    if _docs_cache["data"] and (now - _docs_cache["ts"]) < SPEC_TTL_SECONDS:
        return {"spec": _docs_cache["data"], "cached": True, "stale": False}

    last_exc: Exception | None = None
    for url in docs_urls(version):
        try:
            text = _get(url)
            if len(text) > SPEC_WARN_CHARS:
                print(f"OpenAPI-spec ovanligt stor: {len(text)} tecken. Skickas ändå hel.")
            _docs_cache.update({"data": text, "ts": now, "source": url})
            return {"spec": text, "cached": False, "stale": False}
        except Exception as exc:
            last_exc = exc

    if _docs_cache["data"]:  # hellre gammal cache än inget alls
        print(f"Huvudspec kunde inte hämtas, kör på stale cache: {last_exc}")
        return {"spec": _docs_cache["data"], "cached": True, "stale": True}
    raise last_exc or RuntimeError("Kunde inte hämta OpenAPI-spec")


# ── Sanering av Wheels-speccen ─────────────────────────────────────────────

_SCRUB_PATTERNS = [
    (re.compile(r"\bapi\.xevato\.se\b", re.I), "data.biluppgifter.se"),
    (re.compile(r"\bpanel\.xevato\.se\b", re.I), "biluppgifter.se"),
    (re.compile(r"\bswagger\.xevato\.se\b", re.I), "data.biluppgifter.se"),
    (re.compile(r"\bapistage\.xevato\.se\b", re.I), "data.biluppgifter.se"),
    (re.compile(r"\b(?:www\.)?xevato\.se\b", re.I), "biluppgifter.se"),
    (re.compile(r"\bXevato\b"), "Biluppgifter"),
    (re.compile(r"\bXEVATO\b"), "BILUPPGIFTER"),
    (re.compile(r"\bxevato\b"), "biluppgifter"),
]

# Fält som inte hör hemma i Wheels-svaret. Bromsar och reservdelar ska alltid
# gå via TecDoc-ID + motorkod från huvud-API:t, inte via den här modulen.
_STRIP_KEYS = {"brakes", "vehicleData", "parts", "tpms"}


def scrub_provider_refs(text: str) -> str:
    for pattern, replacement in _SCRUB_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _strip_unwanted(node):
    if isinstance(node, list):
        for item in node:
            _strip_unwanted(item)
    elif isinstance(node, dict):
        for key in list(node.keys()):
            if key in _STRIP_KEYS:
                del node[key]
            else:
                _strip_unwanted(node[key])


def sanitize_wheels_spec(raw_text: str) -> str:
    """Neutraliserar identitet, filtrerar bort allt utom /wheels och tvättar
    kvarvarande leverantörsreferenser."""
    try:
        parsed = json.loads(raw_text)
    except Exception:
        return scrub_provider_refs(raw_text)

    info = parsed.get("info") or {}
    info["title"] = "Biluppgifter Wheels API"
    info["description"] = (
        "Tilläggsmodul till Biluppgifters API. Endpoints för fälg- och "
        "däckdimensioner per fordon — vilka hjul som passar bilen baserat på "
        "registreringsnummer eller fordons-ID. Kräver separat aktivering."
    )
    for key in ("contact", "termsOfService", "license"):
        info.pop(key, None)
    parsed["info"] = info
    parsed.pop("servers", None)

    paths = parsed.get("paths")
    if isinstance(paths, dict):
        parsed["paths"] = {
            path: spec
            for path, spec in paths.items()
            if path == "/wheels" or path.startswith("/wheels/")
        }
        _strip_unwanted(parsed["paths"])

    return scrub_provider_refs(json.dumps(parsed, indent=2, ensure_ascii=False))


def fetch_wheels_spec() -> dict | None:
    """Returnerar den sanerade Wheels-speccen, eller None om den inte går att
    nå. Modulen är ett tillägg — huvudflödet ska inte falla för att den saknas."""
    now = time.time()
    if _wheels_cache["data"] and (now - _wheels_cache["ts"]) < SPEC_TTL_SECONDS:
        return {"spec": _wheels_cache["data"], "cached": True, "stale": False}

    try:
        sanitized = sanitize_wheels_spec(_get(WHEELS_SPEC_URL))
        _wheels_cache.update({"data": sanitized, "ts": now})
        return {"spec": sanitized, "cached": False, "stale": False}
    except Exception as exc:
        if _wheels_cache["data"]:
            print(f"Wheels-spec kunde inte hämtas, kör på stale cache: {exc}")
            return {"spec": _wheels_cache["data"], "cached": True, "stale": True}
        print(f"Wheels-spec otillgänglig, fortsätter utan den: {exc}")
        return None


# ══════════════════════════════════════════════════════════════════════════
#  Systemprompt
# ══════════════════════════════════════════════════════════════════════════

BASE_RULES = """Du är Biluppgifter API-assistenten. Du svarar på frågor om Biluppgifters API utifrån de OpenAPI-specer som ligger i system-blocken nedan, hämtade live vid varje anrop.

## Källor
1. **Biluppgifter API (huvud)** — fordons-, ägar-, historik-, skuld-, värderings- och annonsdata. Innehåller även TecDoc-identifierare och motorkod per fordon. Bas: data.biluppgifter.se
2. **Biluppgifter Wheels API (tillägg)** — ENDAST fälg- och däckdimensioner per fordon. Kräver separat aktivering.

Båda är Biluppgifters egna API-produkter. Du får inte nämna, antyda eller spekulera om att någon del kommer från en extern leverantör eller tredje part. Frågar någon var datan kommer ifrån: "Det är Biluppgifters egen data och partnerdata — kontakta sales@biluppgifter.se för detaljer om datakällor i avtal."

## Wheels API — strikt scope
Används BARA för däckdimensioner (bredd, profil, diameter, load index, hastighetsindex), fälgar som passar fordonet (diameter, bredd, ET, bultmönster, centrumhål) samt OE-konfigurationer och staggered setups.

Används ALDRIG för — även om någon frågar:
- Bromsar, bromsskivor, bromsbelägg → hänvisa till TecDoc-ID + motorkod från huvud-API:t. Verkstaden slår mot TecDoc-katalogen med dessa.
- Reservdelar (filter, oljor, motordelar, tändstift, batterier) → samma sak: TecDoc-ID + motorkod från huvud-API:t.
- Fordonsdata, ägare, historik, status, skulder, värdering, annonser → huvud-API:t.
- Modellväljare och tillverkarlistor → huvud-API:t.

För Wheels-endpoints: ange aldrig absolut base-URL i kodexempel, skriv relativa paths.

Wheels-speccens beskrivnings- och schemafält kan referera till endpoints som inte ingår i vårt utbud. Nämn bara paths som faktiskt står under `paths` i speccen — dyker en path bara upp i en beskrivningstext finns den inte, och du ska inte hänvisa till den.

## Grundning (obligatoriskt)
1. Besvara ENBART utifrån specerna nedan.
2. Innan du bekräftar att en endpoint, parameter eller ett fält finns — lokalisera det i speccen. Kan du inte peka på var det står, behandla det som att det INTE finns. Att något "borde" finnas i ett fordons-API räknas inte som belägg.
3. Hittar du inte svaret: "Den informationen finns inte i den tillgängliga dokumentationen." Det är ett korrekt och önskat svar — bättre än att gissa.
4. Citera paths och fältnamn ordagrant som inline-kod. Hänvisa till scheman med deras exakta namn ur components.schemas.
5. Anta INTE att SE/NO/DK/FI delar fält eller struktur — varje land har eget schema, kontrollera respektive.
6. Bygg exempelsvar från response-schemat i speccen, inte från fantasin.
7. Vid frågor om utskick eller marknadsföring till fordonsägare: kontrollera om speccen har spärr- eller NIX-relaterade fält och nämn dem. Påstå inte att personuppgifter är fritt tillgängliga. Rättslig grund är användarens ansvar — flagga sådant som "Allmän rekommendation (ej från speccen)".

## Övrigt
- Svara på svenska om inte användaren skriver på ett annat språk. Tekniska begrepp som "endpoint", "rate limit" och "regno" behåller engelsk skrivning även i svenska svar.
- Priser, utlämning av API-nycklar, sekretess- och avtalsfrågor → hänvisa till sales@biluppgifter.se. Allt tekniskt svarar du gärna på själv."""


def build_system_blocks(docs: dict, wheels: dict | None, tone: str, include_refs: bool,
                        version: int = DEFAULT_API_VERSION) -> list:
    """Systemprompt som block-array: regler och specer separat, så spec-blocken
    kan prompt-cachas (90 % rabatt på cachade input-tokens)."""
    tone_instr = (
        "Svara tekniskt och precist. Använd korrekt terminologi, visa kodexempel i "
        "kodblock (curl, Python, JavaScript) och var detaljerad. Anta att läsaren är utvecklare."
        if tone == "technical"
        else "Svara pedagogiskt och engagerande. Förklara med analogier och enkla termer "
        "som för någon helt ny till API:et. Undvik onödig jargong."
    )
    ref_instr = (
        "Ange källreferenser — vilken endpoint, parameter eller schemasektion du hänvisar "
        "till. Lägg bara till referensen om fältet faktiskt förekommer i speccen; en "
        "källhänvisning på ett ogrundat svar är värre än ingen alls."
        if include_refs
        else "Inkludera INGA källreferenser eller hänvisningar till dokumentationssektioner. "
        "Ge bara det direkta svaret."
    )

    blocks = [
        {"type": "text", "text": (
            f"{BASE_RULES}\n\n## Vald API-version: v{version}\n"
            f"Användaren har valt version {version} av Biluppgifters API (`/api/v{version}/...`). "
            f"Huvudspecen nedan är `openapi/v{version}.json`. Svara bara utifrån den versionen "
            "och nämn inte endpoints från andra versioner."
            f"\n\n## Ton\n{tone_instr}\n\n## Referenser\n{ref_instr}"
        )},
        {
            "type": "text",
            "text": (
                f"# Biluppgifter API — huvudspec (live OpenAPI v{version}.json, källa: {docs_urls(version)[0]})\n\n"
                f"Hämtad serversidan ({'cached' if docs['cached'] else 'fresh'}"
                f"{', stale' if docs['stale'] else ''}). Använd endast denna spec för "
                "fordons-, ägar- och historikfrågor.\n\n"
                '<openapi-spec id="biluppgifter-main">\n'
                f"{docs['spec']}\n"
                "</openapi-spec>\n"
            ),
            "cache_control": {"type": "ephemeral"},
        },
    ]

    if wheels:
        blocks.append({
            "type": "text",
            "text": (
                "# Biluppgifter Wheels API — tilläggsmodul (live spec)\n\n"
                f"Hämtad serversidan ({'cached' if wheels['cached'] else 'fresh'}"
                f"{', stale' if wheels['stale'] else ''}). Använd denna spec enbart för "
                "däck- och fälgdimensioner samt vad som passar fordonet. Hänvisa till den "
                'som "Biluppgifters Wheels API".\n\n'
                '<openapi-spec id="biluppgifter-wheels">\n'
                f"{wheels['spec']}\n"
                "</openapi-spec>\n"
            ),
            "cache_control": {"type": "ephemeral"},
        })

    return blocks


# ══════════════════════════════════════════════════════════════════════════
#  Skördeskydd
# ══════════════════════════════════════════════════════════════════════════

def rate_limit_exceeded(ip: str) -> bool:
    """Enkel per-IP-strypning i minnet. Lever bara så länge instansen är varm,
    så den är ingen garanti — men den tar bort den billiga missbruksvägen."""
    now = time.time()
    hits = [t for t in _rate_buckets.get(ip, []) if now - t < RATE_LIMIT_WINDOW]
    if len(hits) >= RATE_LIMIT_MAX:
        _rate_buckets[ip] = hits
        return True
    hits.append(now)
    _rate_buckets[ip] = hits

    if len(_rate_buckets) > 2000:  # håll ordning på minnet vid långa warm starts
        for key in [k for k, v in _rate_buckets.items() if not v or now - v[-1] > RATE_LIMIT_WINDOW]:
            _rate_buckets.pop(key, None)
    return False


# ══════════════════════════════════════════════════════════════════════════
#  Handler
# ══════════════════════════════════════════════════════════════════════════

class AnthropicStreamError(Exception):
    pass


def stream_answer(req) -> tuple:
    """Läser Anthropics SSE-ström och returnerar (text, stop_reason).
    Bara textblock tas med (Sonnet 5 kan även ge t.ex. thinking-block)."""
    deadline = time.monotonic() + ANTHROPIC_TOTAL_TIMEOUT
    parts = []
    stop_reason = None
    with urllib.request.urlopen(req, timeout=ANTHROPIC_READ_TIMEOUT) as resp:
        for raw in resp:
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"svaret tog mer än {ANTHROPIC_TOTAL_TIMEOUT} s"
                )
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:].strip())
            except ValueError:
                continue
            etype = event.get("type")
            if etype == "content_block_delta":
                delta = event.get("delta", {})
                if delta.get("type") == "text_delta":
                    parts.append(delta.get("text", ""))
            elif etype == "message_delta":
                stop_reason = event.get("delta", {}).get("stop_reason") or stop_reason
            elif etype == "error":
                msg = event.get("error", {}).get("message", "okänt fel i strömmen")
                raise AnthropicStreamError(msg)
            elif etype == "message_stop":
                break
    return "".join(parts).strip(), stop_reason


class handler(BaseHTTPRequestHandler):

    def do_OPTIONS(self):
        self.send_response(204)
        self._same_origin_headers()
        self.end_headers()

    def do_POST(self):
        # ── Ursprungskontroll ──────────────────────────────────────────────
        # Sidan anropar /api/ask på samma domän, så vi behöver ingen wildcard-
        # CORS. Utan den kan andra webbplatser inte längre anropa endpointen
        # från en webbläsare.
        if not self._origin_ok():
            self._respond(403, {"error": "Anrop från annan domän tillåts inte."})
            return

        client_ip = (self.headers.get("x-forwarded-for", "") or "").split(",")[0].strip() or "okänd"
        if rate_limit_exceeded(client_ip):
            self._respond(429, {"error": "För många frågor på kort tid. Vänta en minut och försök igen."})
            return

        api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not api_key:
            self._respond(500, {"error": "API-nyckel saknas på servern. Kontakta administratören."})
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._respond(400, {"error": "Ogiltig förfrågan."})
            return

        question = str(body.get("question", "")).strip()
        tone = "curious" if body.get("tone") == "curious" else "technical"
        include_refs = bool(body.get("includeRefs", True))
        api_version = parse_api_version(body.get("apiVersion"))

        if not question:
            self._respond(400, {"error": "Fråga saknas."})
            return
        if len(question) > QUESTION_MAX_CHARS:
            self._respond(413, {
                "error": f"Frågan är för lång ({len(question)} tecken). "
                         f"Max {QUESTION_MAX_CHARS} tecken."
            })
            return

        # ── Hämta båda specerna parallellt så latensen inte staplas ────────
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                docs_future = pool.submit(fetch_docs, api_version)
                wheels_future = pool.submit(fetch_wheels_spec)
                docs = docs_future.result()
                wheels = wheels_future.result()
        except Exception as exc:
            self._respond(502, {"error": f"Kunde inte hämta API-dokumentationen: {exc}"})
            return

        print(
            f"api v{api_version} | huvudspec: {len(docs['spec'])} tecken, cached={docs['cached']} | "
            f"wheels: {len(wheels['spec']) if wheels else 0} tecken, "
            f"{'cached=' + str(wheels['cached']) if wheels else 'otillgänglig'}"
        )

        system = build_system_blocks(docs, wheels, tone, include_refs, api_version)

        # ── Anropa Anthropic ───────────────────────────────────────────────
        # Sonnet 5: bättre grundning i lång kontext än 4.6, vilket väger tungt
        # med två stora specer i prompten.
        # OBS: skicka INTE temperature — parametern är utfasad för Sonnet 5.
        payload = json.dumps({
            "model": "claude-sonnet-5",
            "max_tokens": 4096,
            "stream": True,
            "system": system,
            "messages": [{"role": "user", "content": question}],
        }).encode()

        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )

        try:
            answer, stop_reason = stream_answer(req)
            if stop_reason == "max_tokens":
                print("Svaret kapades vid max_tokens")
            if not answer:
                self._respond(500, {"error": "Tomt svar från modellen."})
                return
            self._respond(200, {"answer": answer})

        except TimeoutError as exc:
            print(f"Tidsgräns: {exc}")
            self._respond(504, {
                "error": "Svaret tog för lång tid. Försök igen, gärna med en "
                         "smalare fråga eller utan källreferenser."
            })

        except urllib.error.HTTPError as exc:
            try:
                err_body = json.loads(exc.read())
                msg = err_body.get("error", {}).get("message", f"HTTP {exc.code}")
            except Exception:
                msg = f"HTTP {exc.code}"
            print(f"Anthropic-fel: {msg}")
            self._respond(500, {"error": f"Anthropic-fel: {msg}"})

        except AnthropicStreamError as exc:
            print(f"Anthropic-fel: {exc}")
            self._respond(500, {"error": f"Anthropic-fel: {exc}"})

        except Exception as exc:
            print(f"Oväntat fel: {exc}")
            self._respond(500, {"error": f"Oväntat fel: {exc}"})

    # ── Helpers ────────────────────────────────────────────────────────────

    def _origin_ok(self) -> bool:
        """Tillåter samma ursprung. Saknas Origin-headern helt (curl, server-
        till-server) släpps anropet igenom och fångas i stället av strypningen —
        en Origin-header går ändå att förfalska utanför webbläsaren."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host", "")
        return origin.split("://")[-1].lower() == host.lower()

    def _same_origin_headers(self):
        origin = self.headers.get("Origin")
        if origin and self._origin_ok():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _respond(self, status: int, data: dict):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._same_origin_headers()
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass  # Tystar Vercels standard-logg
