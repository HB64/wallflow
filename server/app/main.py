from datetime import datetime, timedelta
from pathlib import Path
import re
import time
import yaml
import requests
import schedule

import db
import httpserver
import settings_store
import tags_store
from wallhaven import WallhavenClient

CONFIG_FILE = "/config/config.yaml"

LOG_DIR = Path("/logs")
LOG_FILE = LOG_DIR / "wallflow.log"

WALLPAPER_DIR = Path("/wallpapers")

DEFAULT_MAX_WALLPAPERS = 100
DEFAULT_MIN_DWELL_DAYS = 3        # bestand blijft altijd minimaal dit aantal dagen met rust
DEFAULT_MAX_RETENTION_DAYS = 30   # vangnet: forceer rotatie als atime-detectie niet blijkt te werken
DEFAULT_CHECK_INTERVAL_HOURS = 24  # laag houden i.v.m. netwerkbelasting
DEFAULT_HTTP_PORT = 8080          # voor de screensaver-app (Android TV e.d.)
SEARCH_DELAY_SECONDS = 1.5        # pauze tussen zoekopdrachten, tegen Wallhaven's rate limit
MAX_ROTATIONS_PER_CYCLE = 20      # begrenst de schade als aanvullen na een grote batch mislukt
MAX_CLIP_REJECTS_PER_CYCLE = 60   # stopt het aanvullen als de AI-filterdrempel te streng blijkt
CHECK_DIR = WALLPAPER_DIR / ".check"  # download-map tijdens de beoordeling (wordt niet geserveerd)

_APIKEY_PATTERN = re.compile(r"apikey=[^&\s]+")


def _redact(message: str) -> str:
    """Verwijdert de apikey-waarde uit een foutmelding, met behoud van de rest
    (nuttig om te zien of het om een timeout, DNS-fout, etc. gaat)."""
    return _APIKEY_PATTERN.sub("apikey=REDACTED", message)


def log(message: str):
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}"

    print(line, flush=True)

    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_config():
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def get_wallpapers():
    WALLPAPER_DIR.mkdir(parents=True, exist_ok=True)

    files = []

    for ext in ("*.jpg", "*.jpeg", "*.png"):
        files.extend(WALLPAPER_DIR.glob(ext))

    return sorted(files)


def check_rotation(conn, min_dwell_days: int, max_retention_days: int):
    """
    Bepaalt welke wallpapers geroteerd (verwijderd + vervangen) mogen worden.

    Een wallpaper komt in aanmerking als:
    - hij minstens min_dwell_days oud is (vangnet, ongeacht "gezien"-status), EN
    - de Android-app expliciet gemeld heeft dat hij daadwerkelijk als
      achtergrond getoond is (last_shown_at, via POST /wallpapers/<naam>/seen),
      OF hij ouder is dan max_retention_days (vangnet voor als de app een keer
      niet meldt, bijv. screensaver stond uit).

    Bewust GEEN gebruik meer van bestands-atime hiervoor: die wordt ook
    aangeraakt door bijv. een Windows-diavoorstelling die het bestand
    periodiek leest zonder dat er bewust naar gekeken wordt, wat tot te
    snelle/onterechte rotatie leidde. last_known_atime wordt nog wel
    bijgehouden (puur informatief), maar telt niet meer mee in deze
    beslissing.
    """
    now = datetime.now()
    min_dwell = timedelta(days=min_dwell_days)
    max_retention = timedelta(days=max_retention_days)

    rotatable_ids = []

    for row in db.get_active_wallpapers(conn):
        file_path = WALLPAPER_DIR / row["filename"]

        if not file_path.exists():
            # Handmatig verwijderd of anderszins verdwenen -> opschonen in db.
            db.mark_rotated(conn, row["wallhaven_id"])
            log(f"Bestand ontbreekt, db opgeschoond: {row['filename']}")
            continue

        downloaded_at = datetime.fromisoformat(row["downloaded_at"])
        age = now - downloaded_at

        if age < min_dwell:
            continue  # nog te vers, sowieso met rust laten

        try:
            atime = datetime.fromtimestamp(file_path.stat().st_atime)
            db.update_atime(conn, row["wallhaven_id"], atime.isoformat())
        except OSError:
            pass  # puur informatief, geen kritiek pad

        shown = row["last_shown_at"] is not None
        expired = age > max_retention

        if shown or expired:
            reason = "getoond in Android-app" if shown else "max. bewaartermijn bereikt"
            log(f"Wallpaper {row['filename']} komt in aanmerking voor rotatie ({reason})")
            rotatable_ids.append(row["wallhaven_id"])

    return rotatable_ids


def rotate_wallpaper(conn, wallhaven_id: str):
    row = db.get_wallpaper(conn, wallhaven_id)

    if row is None:
        return

    file_path = WALLPAPER_DIR / row["filename"]
    file_path.unlink(missing_ok=True)

    db.mark_rotated(conn, wallhaven_id)
    log(f"Verwijderd: {row['filename']}")


def clip_score(path: Path, include_tags, exclude_tags):
    """(score, beste_match) via clip_filter, of None als de beoordeling
    mislukt. Bij een fout blijft de afbeelding dus staan."""
    try:
        import clip_filter  # pas hier laden: de server start ook zonder model
        return clip_filter.score(path, include_tags, exclude_tags)
    except Exception as e:
        log(f"AI-beoordeling mislukt, afbeelding blijft staan: {type(e).__name__} - {e}")
        return None


def fill_wallpapers(client: WallhavenClient, conn, needed: int, max_attempts: int = 80):
    """Downloadt tot 'needed' nieuwe, nog niet eerder geziene wallpapers.

    Elke aanroep van search() gebruikt een nieuwe willekeurige tag, dus een
    leeg resultaat betekent alleen dat DIE ene tag/pagina niks opleverde -
    niet dat er niks meer te vinden is. Daarom bij een leeg resultaat gewoon
    doorgaan naar de volgende poging (nieuwe tag), in plaats van meteen
    stoppen.

    Tussen elke zoekopdracht zit een korte pauze (SEARCH_DELAY_SECONDS) om
    Wallhaven's rate limit te respecteren. Bij een 429 (rate limit bereikt)
    stopt deze cyclus meteen i.p.v. door te blijven proberen - dat lost het
    toch niet op en vult alleen het logbestand.
    """
    downloaded = 0
    attempt = 0
    rejected = 0

    # AI-filter (instelbaar via /ui): 0 = uit. Instelling en tags worden per cyclus gelezen.
    min_clip = settings_store.get_settings().get("clip_min_score", 0) / 100
    include_tags, exclude_tags = tags_store.get_tags()

    while downloaded < needed and attempt < max_attempts and rejected < MAX_CLIP_REJECTS_PER_CYCLE:
        attempt += 1

        try:
            results = client.search(page=1)
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status == 429:
                log(
                    f"Wallhaven rate limit bereikt (poging {attempt}) - "
                    "cyclus wordt hier gestopt, volgende poging bij de eerstvolgende cyclus."
                )
                break
            # Bewust geen {e} loggen: de foutmelding van requests bevat de
            # volledige request-URL inclusief de apikey.
            log(f"Zoeken op Wallhaven mislukt (poging {attempt}): HTTP-fout (status {status})")
            time.sleep(SEARCH_DELAY_SECONDS)
            continue
        except requests.RequestException as e:
            log(f"Zoeken op Wallhaven mislukt (poging {attempt}): {type(e).__name__} - {_redact(str(e))}")
            time.sleep(SEARCH_DELAY_SECONDS)
            continue

        if not results:
            log(f"Geen (bruikbare) resultaten bij poging {attempt}, volgende tag proberen.")
            time.sleep(SEARCH_DELAY_SECONDS)
            continue

        for wp in results:
            if downloaded >= needed:
                break

            if db.is_known(conn, wp["id"]):
                continue  # al eerder gedownload (actief of al geroteerd)

            try:
                score = match = None

                if min_clip > 0:
                    # Eerst buiten de geserveerde map, zodat een afgekeurde
                    # afbeelding nooit even bij de Shield terecht kan komen.
                    path = client.download(wp, CHECK_DIR)
                    result = clip_score(path, include_tags, exclude_tags)

                    if result is None:
                        min_clip = 0  # beoordeling werkt niet: rest van deze cyclus zonder filter
                    else:
                        score, match = result

                    if score is not None and score < min_clip:
                        path.unlink(missing_ok=True)
                        # Zelfde behandeling als een handmatig verwijderde: het ID
                        # blijft bekend en wordt dus nooit opnieuw gedownload.
                        db.add_wallpaper(conn, wp["id"], path.name, wp["extension"])
                        db.mark_rotated(conn, wp["id"])
                        rejected += 1
                        log(f"Afgekeurd door AI-filter (score {score:.2f} < {min_clip:.2f}, lijkt op '{match}'): {path.name}")
                        continue

                    path = path.replace(WALLPAPER_DIR / path.name)
                else:
                    path = client.download(wp, WALLPAPER_DIR)

                db.add_wallpaper(conn, wp["id"], path.name, wp["extension"])
                downloaded += 1
                suffix = f" (AI-score {score:.2f}, lijkt op '{match}')" if score is not None else ""
                log(f"Gedownload: {path.name}{suffix}")
            except requests.RequestException as e:
                log(f"Download mislukt voor {wp['id']}: {type(e).__name__} - {e}")

        time.sleep(SEARCH_DELAY_SECONDS)

    return downloaded


def run_cycle(client: WallhavenClient, conn, settings: dict, rotation_defaults: dict):
    log("Rotatiecyclus gestart.")

    # Als Wallhaven nu niet bereikbaar is, dan heeft rotatie geen zin: er kan
    # toch niks aangevuld worden. Liever de hele cyclus overslaan dan
    # wallpapers verwijderen die niet vervangen kunnen worden - dat is precies
    # wat er misging tijdens een Wallhaven-storing (78 -> 34 in 1 cyclus).
    if not client.test_connection():
        log("Wallhaven niet bereikbaar - cyclus overgeslagen (geen rotatie, geen downloadpogingen).")
        return

    # Bij elke cyclus vers inlezen (i.p.v. de waarden van bij het opstarten),
    # zodat een wijziging via /ui direct bij de eerstvolgende cyclus actief
    # is, zonder herstart van de container.
    rotation = settings_store.get_settings(rotation_defaults)

    rotatable = check_rotation(
        conn,
        min_dwell_days=rotation["min_dwell_days"],
        max_retention_days=rotation["max_retention_days"],
    )

    if len(rotatable) > MAX_ROTATIONS_PER_CYCLE:
        log(
            f"{len(rotatable)} wallpapers komen in aanmerking voor rotatie, maar per cyclus "
            f"worden er max. {MAX_ROTATIONS_PER_CYCLE} verwijderd (de rest volgt een volgende "
            "cyclus) - beperkt de schade als het aanvullen hierna alsnog misloopt."
        )
        rotatable = rotatable[:MAX_ROTATIONS_PER_CYCLE]

    for wallhaven_id in rotatable:
        rotate_wallpaper(conn, wallhaven_id)

    needed = settings["max_wallpapers"] - db.count_active(conn)

    if needed > 0:
        # Als er in 1 cyclus veel wallpapers tegelijk over de min_dwell-grens
        # komen (en dus geroteerd worden), moet er in diezelfde cyclus ook
        # genoeg ruimte zijn om ze weer aan te vullen - anders daalt het
        # actieve aantal per saldo. 200 pogingen bleek te veel (rate limit),
        # dus nu een lager aantal gecombineerd met een pauze tussen pogingen.
        fill_wallpapers(client, conn, needed)

    log(
        f"Cyclus klaar. Actieve wallpapers: {db.count_active(conn)}/{settings['max_wallpapers']} "
        f"(min_dwell={rotation['min_dwell_days']}d, max_retention={rotation['max_retention_days']}d)"
    )


def scheduled_job(client: WallhavenClient, conn, settings: dict, rotation_defaults: dict):
    """Wrapper rond run_cycle die de scheduler blijft draaien, ook na een fout."""
    try:
        run_cycle(client, conn, settings, rotation_defaults)
    except Exception as e:
        log(f"Onverwachte fout tijdens cyclus: {e}")


if __name__ == "__main__":

    config = load_config()

    wallflow_config = config.get("wallflow", {})
    settings = {
        "max_wallpapers": wallflow_config.get("max_wallpapers", DEFAULT_MAX_WALLPAPERS),
        "min_dwell_days": wallflow_config.get("min_dwell_days", DEFAULT_MIN_DWELL_DAYS),
        "max_retention_days": wallflow_config.get("max_retention_days", DEFAULT_MAX_RETENTION_DAYS),
        "check_interval_hours": wallflow_config.get("check_interval_hours", DEFAULT_CHECK_INTERVAL_HOURS),
        "http_port": wallflow_config.get("http_port", DEFAULT_HTTP_PORT),
    }

    # Startwaarden voor min_dwell_days/max_retention_days komen uit
    # config.yaml. Ze worden meteen weggeschreven naar settings.json (als dat
    # nog niet bestaat), zodat het gedrag bij deze upgrade niet verandert -
    # pas een wijziging via /ui wijkt daarna af van config.yaml.
    rotation_defaults = {
        "min_dwell_days": settings["min_dwell_days"],
        "max_retention_days": settings["max_retention_days"],
    }
    settings_store.get_settings(rotation_defaults)

    log("========================================")
    log("WallFlow starting...")
    log("Configuration loaded.")

    WALLPAPER_DIR.mkdir(parents=True, exist_ok=True)
    httpserver.start_server(WALLPAPER_DIR, port=settings["http_port"], rotation_defaults=rotation_defaults)
    log(f"HTTP-server gestart op poort {settings['http_port']} (/wallpapers).")

    client = WallhavenClient(
        api_key=config["wallhaven"]["api_key"]
    )

    if client.test_connection():
        log("Wallhaven connection successful.")
    else:
        log("Wallhaven connection failed (blijft periodiek opnieuw proberen).")

    with db.get_connection() as conn:
        wallpapers = get_wallpapers()
        log(f"Wallpapers aanwezig op schijf: {len(wallpapers)}")
        log(f"Actief volgens database: {db.count_active(conn)}/{settings['max_wallpapers']}")

        # Direct 1 cyclus bij opstarten, daarna periodiek.
        scheduled_job(client, conn, settings, rotation_defaults)

        schedule.every(settings["check_interval_hours"]).hours.do(
            scheduled_job, client, conn, settings, rotation_defaults
        )

        log(f"Volgende checks elke {settings['check_interval_hours']} uur.")
        log("Waiting for jobs...")
        log("========================================")

        while True:
            schedule.run_pending()
            time.sleep(60)
