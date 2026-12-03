# Biluppgifter API-assistent

En enkel webbapp där besökare kan ställa frågor om Biluppgifters API.
Svaren baseras uteslutande på https://data.biluppgifter.se/.

## Deploy till Vercel (5 minuter)

### 1. Installera Vercel CLI
```bash
npm install -g vercel
```

### 2. Logga in
```bash
vercel login
```

### 3. Deploya
```bash
cd biluppgifter-agent
vercel --prod
```

### 4. Lägg till API-nyckel
Gå till **Vercel Dashboard → ditt projekt → Settings → Environment Variables** och lägg till:

| Namn                | Värde           |
|---------------------|-----------------|
| `ANTHROPIC_API_KEY` | `sk-ant-api…`   |

Hämta din nyckel på https://console.anthropic.com

### 5. Redeploya (för att variabeln ska gälla)
```bash
vercel --prod
```

## Projektstruktur

```
biluppgifter-agent/
├── api/
│   └── ask.py          # Python serverless function (håller API-nyckeln)
├── public/
│   ├── index.html      # Frontend
│   ├── plate.png       # Favicon
│   └── plate.svg
└── vercel.json         # Routing-konfiguration
```

## Hur det fungerar

1. Besökaren skriver en fråga, väljer ton (Tekniskt/Nyfiket) och om källreferenser ska inkluderas.
2. Webbläsaren skickar frågan till `/api/ask` (Python-funktionen på Vercel).
3. Servern hämtar båda specerna parallellt, bygger en systemprompt och anropar Anthropic API.
4. Svaret returneras till webbläsaren och renderas som markdown.

API-nyckeln är aldrig synlig för besökaren.

## Kunskapskällor

Två OpenAPI-specer hämtas live vid varje anrop och cachas 10 minuter per instans:

| Spec | Innehåll |
|---|---|
| Huvudspec (`data.biluppgifter.se/openapi/v1.json`) | Fordons-, ägar-, historik-, skuld-, värderings- och annonsdata |
| Wheels-modulen | Endast fälg- och däckdimensioner per fordon |

Specerna skickas som **rå JSON** — de kondenseras inte. Den tidigare textsammanfattningen tappade `requestBody`, `required`, enums och response-scheman, vilket gjorde att modellen saknade underlag för den beläggningsregel prompten kräver av den. Båda spec-blocken har `cache_control: ephemeral`, så prompt caching håller kostnaden nere.

Wheels-speccen kommer från en underleverantör och saneras innan modellen ser den: identiteten skrivs om, `servers` och kontaktfält tas bort, allt utom `/wheels`-paths filtreras bort, och `brakes`/`vehicleData`/`parts`/`tpms` strippas ur schemat. Kvarvarande leverantörsreferenser tvättas med regex. Går modulen inte att nå fortsätter anropet utan den.

Frågor om bromsar och reservdelar ska aldrig gå via Wheels — de routas till TecDoc-ID plus motorkod från huvud-API:t. Den regeln ligger i systemprompten.

## Skydd mot missbruk

Endpointen är öppen — det här är den enkla publika varianten, ingen inloggning. Men:

- **Ingen wildcard-CORS.** Anrop från främmande `Origin` avvisas med 403. Frontend ligger på samma domän och påverkas inte.
- **Längdgräns** på 2 000 tecken per fråga, speglad med `maxlength` i formuläret.
- **Strypning** på 10 anrop per IP och minut, i minnet. Den lever bara så länge instansen är varm och är alltså ingen garanti — men den tar bort den billiga missbruksvägen.

Behövs hårdare skydd är nästa steg en delad hemlighet mellan frontend och function, eller riktig rate limiting i Vercel KV/Upstash.

## Timeouts

`maxDuration` är 300 s. Spec-hämtningen har 10 s per spec (parallellt). Svaret från Anthropic streamas (`"stream": true`): varje läsning får vänta högst 60 s (`ANTHROPIC_READ_TIMEOUT`) och hela svaret högst 270 s (`ANTHROPIC_TOTAL_TIMEOUT`), så funktionen hinner returnera sitt eget felmeddelande (504) i stället för att kapas av plattformen. Tidigare väntade funktionen högst 40 s på hela svaret, och långa svar (Nyfiket, v3, källreferenser) föll på "The read operation timed out".
