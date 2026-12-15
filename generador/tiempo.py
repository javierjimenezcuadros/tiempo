"""Generador del módulo del tiempo para un shot de la portada de Xataka.

Escribe en sitio/datos/ una «emisión» por día: un JSON con la previsión de ese
día y los cinco siguientes (DIAS_EMISION), tal como se da ese día. La página
(sitio/index.html) la pinta dentro de un iframe de 620 px de alto: un mapa de
España por puntos (uno por celda del modelo) con la máxima, la mínima y la
lluvia, y la ficha de cada ciudad con su previsión cada 3 horas y la de los
próximos días. El shot de cada fecha se queda así con su previsión.

Seis días y no siete: hasta el paso 144 ECMWF Open Data da datos cada 3 horas
y todos los días tienen la misma tabla; el séptimo caería ya en pasos de 6.

De dónde sale cada cifra (ECMWF Open Data, licencia CC BY 4.0):
  - Máxima, mínima y lluvia del día: IFS determinista, con mx2t3/mn2t3, que no
    pierden el pico entre dos salidas del modelo.
  - Cada 3 horas: temperatura (2t) y lluvia (tp) del determinista. ECMWF Open
    Data no da pasos de una hora.
  - Probabilidad de lluvia y seguridad: los 50 escenarios del ensemble de la
    MISMA pasada. La horquilla se centra en el valor determinista para que el
    mapa y la ficha digan la misma cifra; el ensemble pone la anchura. Para no
    descargar 2,5 GB por ejecución, del ensemble solo se piden los tramos de la
    tarde (máxima) y de la madrugada (mínima), que es donde caen casi siempre.
  - Lo normal: ERA5 1991-2020 (Copernicus), precalculado por ciudad y día del
    año en datos_fijos/ciudades.json (ver herramientas/preparar_tablas.py).

No necesita nada del Mac: solo descarga de ECMWF y las tablas de datos_fijos/.
Así puede correr en GitHub Actions dos veces al día.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

logger = logging.getLogger(__name__)

RAIZ = Path(__file__).resolve().parent.parent
SITIO = RAIZ / "sitio"
DATOS = SITIO / "datos"
FIJOS = RAIZ / "datos_fijos"
CACHE = Path(os.environ.get("TIEMPO_CACHE", RAIZ / "cache"))
TZ = ZoneInfo("Europe/Madrid")
VERSION = 2
DIAS_EMISION = 6       # hoy y cinco más

# Región que se lee de cada GRIB: Península, Baleares, Canarias, Ceuta y Melilla.
LAT_N, LAT_S = 44.6, 27.3
LON_W, LON_E = -18.6, 4.7

PASO_MAX = 144          # último paso cada 3 h de las pasadas 00 y 12 UTC
LLUVIA_MIN = 1.0        # mm en el día: a partir de aquí, «llueve»
LLUVIA_FUERTE = 10.0    # mm en el día
LLUVIA_FRANJA = 0.2     # mm en 3 h: a partir de aquí, esa franja «llueve»

# Fuentes de ECMWF Open Data, por orden: el portal y, si falla, su copia en AWS
# (las mismas direcciones que usa ecmwf-opendata). Aquí los campos se bajan
# pidiendo muchos trozos de cada archivo a la vez, y las copias lo llevan mal:
# AWS contesta a menudo «503 SlowDown» (comprobado el 14/12/2026, también desde
# fuera de GitHub), así que es un último recurso; Google Cloud no lo acepta
# (400) y no se usa. Lo que de verdad protege es reintentar el portal.
URL_FUENTE = {
    "ecmwf": "https://data.ecmwf.int/forecasts",
    "aws": "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
}
FUENTES = list(dict.fromkeys(
    f for f in (os.environ.get("TIEMPO_FUENTE", "ecmwf"), "aws") if f))

# Cuánto se insiste con cada archivo. El 14/12/2026 el portal falló un momento
# («StopIteration» y después «401 Unauthorized» durante una hora) y AWS daba
# «503»: la biblioteca de descarga (multiurl) reintentaba cada 2 minutos hasta
# 500 veces y GitHub cortó la tarea dos veces a los 45 minutos sin publicar nada.
INTENTOS_POR_FUENTE = 2      # se vuelve a probar la misma fuente antes de pasar a otra
ESPERA_ENTRE_INTENTOS = 30   # s
REINTENTOS_HTTP = 3          # los de multiurl dentro de cada intento (antes, 500)
ESPERA_HTTP = 20             # s entre ellos (antes, 120)
SIN_RESPUESTA = 60           # s sin recibir nada: se da la conexión por cortada

# Cuántos archivos se bajan a la vez. ECMWF limita cada conexión (a unos 2,5 MB/s
# el 15/12/2026, y a menudo a la mitad), pero no su suma: medido en GitHub, 1, 2,
# 3 y 6 a la vez dieron 2,5, 4,6, 7,4 y 13 MB/s. No se sube de tres porque el
# portal es gratuito y tiene 500 conexiones para todo el mundo.
A_LA_VEZ = 3

_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
          "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


# ---------------------------------------------------------------------------
# Fechas
# ---------------------------------------------------------------------------

def dia_texto(d: date) -> str:
    """'sábado 21 de noviembre'."""
    return f"{_DIAS[d.weekday()]} {d.day} de {_MESES[d.month - 1]}"


def dia_del_ano(d: date) -> int:
    """Índice 0-365 en un año bisiesto, para las tablas de normales."""
    return date(2024, d.month, d.day).timetuple().tm_yday - 1


def a_utc(d: date) -> datetime:
    """Medianoche peninsular de `d`, en UTC sin zona."""
    return datetime.combine(d, time(0), tzinfo=TZ).astimezone(timezone.utc).replace(tzinfo=None)


def hora_local(t_utc: datetime) -> int:
    return t_utc.replace(tzinfo=timezone.utc).astimezone(TZ).hour


@dataclass
class Ventana:
    """Pasos del modelo que cubren un día peninsular."""
    instantes: list[int]    # 2t cada 3 h dentro del día
    extremos: list[int]     # tramos de mx2t3/mn2t3 cuyo punto medio cae en el día
    ens_max: list[int]      # de esos, los de la tarde (punto medio de 10 a 20 h)
    ens_min: list[int]      # y los de la madrugada (punto medio antes de las 10 h)
    tp: list[int]           # pasos de tp necesarios (acumulado desde el inicio)
    tp_ini: int             # inicio y fin del acumulado del día
    tp_fin: int


def ventana(run: datetime, dia: date) -> Ventana:
    """Traduce el día a pasos de la pasada `run`.

    Raises:
        ValueError si la pasada no cubre el día: empezó más de 3 h después de
        la medianoche o el día acaba después del paso 144.
    """
    h0 = (a_utc(dia) - run).total_seconds() / 3600
    h1 = (a_utc(dia + timedelta(days=1)) - run).total_seconds() / 3600
    if h0 < -3 or h1 > PASO_MAX + 1.5:
        raise ValueError(f"La pasada de las {run:%H} UTC del {run:%d/%m} no cubre el {dia:%d/%m}.")
    pasos = list(range(0, PASO_MAX + 1, 3))
    instantes = [s for s in pasos if h0 <= s < h1]
    extremos = [s for s in pasos if s > 0 and h0 <= s - 1.5 < h1]
    medio = {s: hora_local(run + timedelta(hours=s - 1.5)) for s in extremos}
    ens_max = [s for s in extremos if 10 <= medio[s] < 20] or extremos
    ens_min = [s for s in extremos if medio[s] < 10] or extremos
    tp_ini = min(pasos, key=lambda s: abs(s - h0))
    tp_fin = min(pasos, key=lambda s: abs(s - h1))
    tp = sorted({tp_ini, tp_fin, *instantes, *(s - 3 for s in instantes if s >= 3)})
    return Ventana(instantes, extremos, ens_max, ens_min, tp, tp_ini, tp_fin)


def ultima_pasada(ahora: datetime | None = None) -> datetime:
    """La pasada 00/12 UTC más reciente en teoría (puede no estar publicada aún)."""
    ahora = ahora or datetime.utcnow()
    base = ahora.replace(minute=0, second=0, microsecond=0)
    return base.replace(hour=12 if base.hour >= 12 else 0)


def estado_en(fuente: str, ruta: str) -> int | None:
    """Código HTTP de `ruta` en una fuente (HEAD, sin descargar), o None sin conexión."""
    import requests

    if fuente not in URL_FUENTE:
        return None
    try:
        return requests.head(f"{URL_FUENTE[fuente]}/{ruta}", timeout=20).status_code
    except Exception as e:     # noqa: BLE001
        logger.warning(f"{fuente}: no se pudo consultar ({e})")
        return None


def pasada_publicada(run: datetime, estado=None) -> bool:
    """¿Ha publicado ECMWF la pasada `run` hasta el paso 144 del ensemble? (0,3 s)

    Pregunta por el índice del último paso que usa el módulo en el ensemble, que
    es lo último en salir, sin descargar nada. Solo un 404 quiere decir «aún no
    está». Si el portal rechaza la consulta o no contesta (el 14/12/2026 dio
    «401» a GitHub durante una hora), pregunta a la copia de AWS; si nadie
    contesta claro, la da por publicada y ya lo dirá la descarga.
    """
    estado = estado or estado_en
    ruta = (f"{run:%Y%m%d}/{run:%H}z/ifs/0p25/enfo/"
            f"{run:%Y%m%d%H}0000-{PASO_MAX}h-enfo-ef.index")
    for fuente in FUENTES:
        codigo = estado(fuente, ruta)
        if codigo == 200:
            return True
        if codigo == 404:
            return False
        logger.warning(f"{fuente} responde {codigo or 'nada'} al preguntar por la pasada "
                       f"{run:%d/%m %H} UTC; se pregunta a la siguiente fuente")
    logger.warning(f"Ninguna fuente confirma la pasada {run:%d/%m %H} UTC; se intenta igual")
    return True


def ultima_pasada_publicada(ahora: datetime | None = None, publicada=None) -> datetime:
    """La pasada 00/12 UTC más reciente que ECMWF ya ha publicado entera.

    GitHub lanza las tareas programadas con horas de retraso: decidir por lo que
    está publicado, y no por la hora, hace que una tarea que llega tarde haga lo
    mismo que habría hecho a su hora.
    """
    publicada = publicada or pasada_publicada
    base = ultima_pasada(ahora)
    for k in range(4):
        run = base - timedelta(hours=12 * k)
        if publicada(run):
            return run
    raise RuntimeError(f"ECMWF no tiene publicada ninguna pasada desde la de las {base:%H} UTC del {base:%d/%m} hacia atrás.")


def pasadas_candidatas(dia: date, ahora: datetime | None = None) -> list[datetime]:
    """Pasadas 00/12 UTC que cubren el día, de la más reciente a la más antigua."""
    base = ultima_pasada(ahora)
    out = []
    for k in range(6):
        run = base - timedelta(hours=12 * k)
        try:
            ventana(run, dia)
        except ValueError:
            continue
        out.append(run)
    return out


# ---------------------------------------------------------------------------
# Del grid del modelo a la ciudad
# ---------------------------------------------------------------------------

GRADIENTE = 0.0065       # °C por metro (atmósfera estándar)
CORRECCION_MAX = 1.5     # °C


@dataclass
class Nodo:
    """Celda del modelo que representa a una ciudad."""
    lat: float
    lon: float
    altitud_celda: float
    altitud_ciudad: float

    @property
    def correccion(self) -> float:
        """Grados que se suman al valor de la celda para llevarlo a la ciudad.

        Con tope de ±1,5 °C: si hace falta más, la celda ya no se parece a la
        ciudad y el gradiente estándar inventa. Pasa en Canarias, donde la
        única celda con tierra junto a Las Palmas está a 546 m y el modelo ya
        la calienta más que al mar de al lado (sin tope saldrían +3,5 °C).
        """
        bruta = GRADIENTE * (self.altitud_celda - self.altitud_ciudad)
        return float(np.clip(bruta, -CORRECCION_MAX, CORRECCION_MAX))


def elegir_nodo(lat: float, lon: float, lats: np.ndarray, lons: np.ndarray,
                tierra: np.ndarray, orografia: np.ndarray, altitud_ciudad: float) -> Nodo:
    """La celda de las 3 × 3 más cercanas que mejor representa a la ciudad.

    Solo valen celdas con más de la mitad de tierra (en la costa, la de mar
    daría temperaturas de mar). Entre ellas, la de menor coste: distancia en
    km más un km por cada 10 m de desnivel con la ciudad. Si no hay ninguna
    de tierra, la más cercana.
    """
    i0 = int(np.argmin(np.abs(lats - lat)))
    j0 = int(np.argmin(np.abs(lons - lon)))
    mejor, mejor_coste = (i0, j0), np.inf
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            i, j = i0 + di, j0 + dj
            if not (0 <= i < len(lats) and 0 <= j < len(lons)) or tierra[i, j] < 0.5:
                continue
            dy = (lats[i] - lat) * 111.2
            dx = (lons[j] - lon) * 111.2 * np.cos(np.radians(lat))
            coste = np.hypot(dx, dy) + abs(orografia[i, j] - altitud_ciudad) / 10
            if coste < mejor_coste:
                mejor, mejor_coste = (i, j), coste
    i, j = mejor
    return Nodo(float(lats[i]), float(lons[j]), float(orografia[i, j]), float(altitud_ciudad))


def indices(lats: np.ndarray, lons: np.ndarray, puntos: list) -> tuple[np.ndarray, np.ndarray]:
    """Fila y columna de la rejilla más cercanas a cada (lat, lon)."""
    p = np.asarray(puntos, dtype=float).reshape(-1, 2)
    ii = np.abs(lats[None, :] - p[:, :1]).argmin(axis=1)
    jj = np.abs(lons[None, :] - p[:, 1:]).argmin(axis=1)
    return ii, jj


# ---------------------------------------------------------------------------
# Descargas y lectura (una carpeta de caché por pasada)
# ---------------------------------------------------------------------------

def bajar(run: datetime, nombre: str, **campos) -> Path:
    """Descarga a la caché (o reutiliza) un GRIB de la pasada `run`."""
    destino = CACHE / f"{run:%Y%m%d%H}" / f"{nombre}.grib2"
    if destino.exists() and destino.stat().st_size > 10_000:
        return destino
    destino.parent.mkdir(parents=True, exist_ok=True)
    parcial = destino.with_name(destino.name + ".part")
    peticion = {"date": run.strftime("%Y%m%d"), "time": run.hour, **campos, "target": str(parcial)}
    if peticion.get("type") == "pf":
        peticion["stream"] = "enfo"
    from time import monotonic, sleep

    from ecmwf.opendata import Client

    limitar_reintentos()
    error = None
    for fuente in FUENTES:
        for intento in range(1, INTENTOS_POR_FUENTE + 1):
            try:
                otra = "" if intento == 1 else f", intento {intento}"
                logger.info(f"Descargando {nombre} (pasada {run:%d/%m %H} UTC, {fuente}{otra})…")
                inicio = monotonic()
                Client(source=fuente).retrieve(**peticion)
                parcial.rename(destino)
                mb, seg = destino.stat().st_size / 1e6, max(monotonic() - inicio, 0.1)
                logger.info(f"  {nombre}: {mb:.0f} MB en {seg:.0f} s ({mb / seg:.1f} MB/s)")
                return destino
            except Exception as e:     # noqa: BLE001 — se reintenta o se prueba otra fuente
                parcial.unlink(missing_ok=True)
                error = e
                if no_existe(e):
                    # Dice que no existe (aún no está publicada): la copia de
                    # AWS no la tendrá antes, y preguntarle se quedó una vez 24
                    # minutos colgado antes de decir lo mismo.
                    logger.warning(f"{fuente}: no publicado ({e})")
                    raise RuntimeError(f"No se pudo descargar {nombre}: {e}") from e
                logger.warning(f"{fuente}: {e}")
                if intento < INTENTOS_POR_FUENTE:
                    sleep(ESPERA_ENTRE_INTENTOS)
    raise RuntimeError(f"No se pudo descargar {nombre}: {error}")


def no_existe(e: Exception) -> bool:
    """¿Es un error 404 («no existe»)? No basta con que «404» salga en el texto:
    también sale en las direcciones de algunas fechas (20270404…)."""
    import re

    if getattr(getattr(e, "response", None), "status_code", None) == 404:
        return True
    return re.search(r"(?<!\d)404 Client Error", str(e)) is not None


def limitar_reintentos() -> None:
    """Pone tope a los reintentos de ecmwf-opendata (los hace con multiurl).

    De serie, ante un «503» o un corte de conexión, multiurl reintenta cada 120 s
    hasta 500 veces, y ecmwf-opendata no deja cambiarlo: se sustituyen sus
    `download` y `robust` por los mismos con REINTENTOS_HTTP y ESPERA_HTTP. Así
    un fallo se nota en un minuto y bajar() prueba otra vez u otra fuente. De
    serie tampoco hay límite de espera si el servidor se calla: SIN_RESPUESTA.
    """
    import functools

    try:
        import multiurl
        from ecmwf.opendata import client
    except ImportError:        # en las pruebas, con un cliente de mentira
        return
    if getattr(client, "_tope_de_reintentos", False):
        return
    client.download = functools.partial(
        multiurl.download, maximum_retries=REINTENTOS_HTTP, retry_after=ESPERA_HTTP,
        timeout=SIN_RESPUESTA)
    client.robust = lambda call, *a, **kw: multiurl.robust(
        functools.partial(call, timeout=SIN_RESPUESTA),
        maximum_tries=REINTENTOS_HTTP, retry_after=ESPERA_HTTP)
    client._tope_de_reintentos = True


def leer(path: Path, var: str):
    """Lee `var` recortada a la región, con ejes (number?, step, lat, lon).

    Returns:
        (valores, pasos en horas, latitudes, longitudes)
    """
    import xarray as xr

    with xr.open_dataset(path, engine="cfgrib", backend_kwargs={"indexpath": ""}) as ds:
        da = ds[var].sel(latitude=slice(LAT_N, LAT_S), longitude=slice(LON_W, LON_E)).load()
    if "step" not in da.dims:
        da = da.expand_dims("step")
    da = da.transpose(*[d for d in ("number", "step", "latitude", "longitude") if d in da.dims])
    da = da.sortby("step")
    pasos = [int(round(s / np.timedelta64(1, "h"))) for s in da["step"].values]
    return da.values, pasos, da["latitude"].values, da["longitude"].values


def _por_paso(valores: np.ndarray, pasos: list[int], ventana_tp: list[int]) -> dict[int, np.ndarray]:
    """tp por paso (el paso 0 vale cero y no se descarga). El eje de pasos es el -3."""
    out = {p: np.take(valores, k, axis=-3) for k, p in enumerate(pasos)}
    if 0 in ventana_tp:
        out[0] = np.zeros_like(np.take(valores, 0, axis=-3))
    return out


# ---------------------------------------------------------------------------
# Previsión del día en los puntos del mapa y en las ciudades
# ---------------------------------------------------------------------------

@dataclass
class Prevision:
    run: datetime
    horas: list[int]            # hora peninsular de cada instante
    puntos: dict                # {"max", "min", "lluvia"}: (n_puntos,)
    ciudades: dict              # {"max", "min", "lluvia"}: (n_ciudades,), sin corregir
    horas_t: np.ndarray         # (n_instantes, n_ciudades), sin corregir
    horas_mm: np.ndarray        # (n_instantes, n_ciudades); NaN si no se sabe


def _campo(run: datetime, tipo: str, param: str, pasos: list[int]) -> Path:
    """Descarga (o reutiliza) `param` en esos pasos; el nombre lleva los pasos."""
    nombre = f"{tipo}_{param}_{pasos[0]:03d}-{pasos[-1]:03d}-n{len(pasos)}"
    return bajar(run, nombre, type=tipo, param=param, step=pasos)


def _gr(run: datetime, tipo: str, param: str, pasos: list[int], var: str):
    """Descarga (o reutiliza) y lee `param` en esos pasos."""
    return leer(_campo(run, tipo, param, pasos), var)


def campos_del_dia(run: datetime, dia: date, con_ensemble: bool = True) -> list[tuple]:
    """Lo que piden determinista() y ensemble() para ese día: (tipo, param, pasos)."""
    v = ventana(run, dia)
    tp = [s for s in v.tp if s > 0]
    campos = [("fc", "mx2t3", v.extremos), ("fc", "mn2t3", v.extremos),
              ("fc", "tp", tp), ("fc", "2t", v.instantes)]
    if con_ensemble:
        campos += [("pf", "mx2t3", v.ens_max), ("pf", "mn2t3", v.ens_min), ("pf", "tp", tp)]
    return campos


def precargar(run: datetime, dias: list[date], con_ensemble: bool = True) -> None:
    """Baja a la caché lo de todos esos días, A_LA_VEZ archivos a la vez.

    Solo adelanta trabajo: determinista() y ensemble() encuentran después los
    archivos en la caché. Si uno falla, deja de pedir más y no da error; lo que
    falte lo piden ellos de uno en uno, y deciden qué hacer si sigue fallando.
    """
    campos = [c for d in dias for c in campos_del_dia(run, d, con_ensemble)]
    limitar_reintentos()           # antes de abrir los hilos
    with ThreadPoolExecutor(A_LA_VEZ) as hilos:
        tareas = [hilos.submit(_campo, run, *c) for c in campos]
        for tarea in as_completed(tareas):
            if tarea.cancelled() or tarea.exception() is None:
                continue
            logger.warning(f"Se deja de descargar a la vez: {tarea.exception()}")
            hilos.shutdown(wait=False, cancel_futures=True)
            break


def determinista(run: datetime, dia: date, celdas: list, nodos: list) -> Prevision:
    """Lee el IFS determinista y lo extrae en los puntos del mapa y las ciudades."""
    v = ventana(run, dia)
    vx, _, lats, lons = _gr(run, "fc", "mx2t3", v.extremos, "mx2t3")
    vn, _, _, _ = _gr(run, "fc", "mn2t3", v.extremos, "mn2t3")
    pasos_tp = [s for s in v.tp if s > 0]
    vtp, ptp, _, _ = _gr(run, "fc", "tp", pasos_tp, "tp")
    v2t, _, _, _ = _gr(run, "fc", "2t", v.instantes, "t2m")

    ip, jp = indices(lats, lons, celdas)
    ic, jc = indices(lats, lons, nodos)
    tmax = vx.max(axis=0) - 273.15
    tmin = vn.min(axis=0) - 273.15
    tp = _por_paso(vtp, ptp, v.tp)
    lluvia = np.clip(tp[v.tp_fin] - tp[v.tp_ini], 0, None) * 1000

    franjas = []
    for s in v.instantes:
        if s - 3 in tp:
            franjas.append(np.clip(tp[s][ic, jc] - tp[s - 3][ic, jc], 0, None) * 1000)
        else:                               # el análisis (paso 0): no hay 3 h previas
            franjas.append(np.full(len(nodos), np.nan))
    return Prevision(
        run=run,
        horas=[hora_local(run + timedelta(hours=s)) for s in v.instantes],
        puntos={"max": tmax[ip, jp], "min": tmin[ip, jp], "lluvia": lluvia[ip, jp]},
        ciudades={"max": tmax[ic, jc], "min": tmin[ic, jc], "lluvia": lluvia[ic, jc]},
        horas_t=v2t[:, ic, jc] - 273.15,
        horas_mm=np.array(franjas),
    )


def ensemble(run: datetime, dia: date, nodos: list) -> dict | None:
    """Los 50 escenarios en cada ciudad: máxima, mínima, lluvia del día y por franja.

    Returns:
        {"max", "min", "lluvia"}: (escenarios, ciudades) y "franjas":
        (escenarios, instantes, ciudades), sin corregir; None si el ensemble
        no está (el módulo sale entonces sin seguridad ni probabilidades).
    """
    v = ventana(run, dia)
    pasos_tp = [s for s in v.tp if s > 0]
    try:
        ex, _, lats, lons = _gr(run, "pf", "mx2t3", v.ens_max, "mx2t3")
        en, _, _, _ = _gr(run, "pf", "mn2t3", v.ens_min, "mn2t3")
        etp, ptp, _, _ = _gr(run, "pf", "tp", pasos_tp, "tp")
    except Exception as e:     # noqa: BLE001
        logger.warning(f"Sin ensemble ({e}): saldrá sin seguridad ni probabilidad de lluvia")
        return None
    ic, jc = indices(lats, lons, nodos)
    tp = {p: etp[:, k][:, ic, jc] for k, p in enumerate(ptp)}
    if 0 in v.tp:
        tp[0] = np.zeros_like(next(iter(tp.values())))
    franjas = np.stack([
        (tp[s] - tp[s - 3]) * 1000 if s - 3 in tp else np.full(tp[v.tp_fin].shape, np.nan)
        for s in v.instantes], axis=1)
    return {
        "max": ex[..., ic, jc].max(axis=1) - 273.15,
        "min": en[..., ic, jc].min(axis=1) - 273.15,
        "lluvia": np.clip(tp[v.tp_fin] - tp[v.tp_ini], 0, None) * 1000,
        "franjas": franjas,
    }


# ---------------------------------------------------------------------------
# Cifras de la ficha
# ---------------------------------------------------------------------------

def confianza(dispersion: float) -> str:
    """Seguridad según lo que se separan los escenarios (p90 − p10, °C).

    Los mismos umbrales que el gráfico «¿Qué seguridad hay?» de BenBaso.
    """
    if dispersion <= 3:
        return "alta"
    if dispersion <= 6:
        return "media"
    return "baja"


def horquilla(central: float, escenarios: np.ndarray) -> tuple[list[int], float]:
    """Horquilla probable (p10-p90 del ensemble) centrada en el valor determinista."""
    p10, p50, p90 = np.nanpercentile(escenarios, [10, 50, 90])
    c = round(central)
    return [min(round(central - (p50 - p10)), c), max(round(central + (p90 - p50)), c)], float(p90 - p10)


def ficha_ciudad(tmax: float, tmin: float, lluvia: float, normal: tuple | None,
                 ens: dict | None = None) -> dict:
    """Cifras de una ciudad tal como las lee la página."""
    f = {
        "max": round(tmax), "min": round(tmin), "lluvia": round(float(lluvia), 1),
        "max_normal": None, "min_normal": None, "max_dif": None, "min_dif": None,
        "max_rango": None, "min_rango": None, "seguridad": None,
        "prob_lluvia": None, "prob_lluvia_fuerte": None,
    }
    if normal is not None:
        f.update(max_normal=round(normal[0]), min_normal=round(normal[1]),
                 max_dif=round(tmax - normal[0]), min_dif=round(tmin - normal[1]))
    if ens is not None:
        f["max_rango"], s_max = horquilla(tmax, ens["max"])
        f["min_rango"], s_min = horquilla(tmin, ens["min"])
        f["seguridad"] = confianza(max(s_max, s_min))
        f["prob_lluvia"] = int(round(100 * np.mean(ens["lluvia"] >= LLUVIA_MIN)))
        f["prob_lluvia_fuerte"] = int(round(100 * np.mean(ens["lluvia"] >= LLUVIA_FUERTE)))
    return f


def filas_horas(horas: list[int], temps: np.ndarray, mm: np.ndarray,
                franjas_ens: np.ndarray | None) -> list[list]:
    """[[hora, temperatura, probabilidad de lluvia (%), mm], …] cada 3 h."""
    filas = []
    for k, h in enumerate(horas):
        p = None
        if franjas_ens is not None and not np.all(np.isnan(franjas_ens[:, k])):
            p = int(round(100 * np.mean(franjas_ens[:, k] >= LLUVIA_FRANJA)))
        litros = None if np.isnan(mm[k]) else round(float(mm[k]), 1)
        filas.append([int(h), round(float(temps[k])), p, litros])
    return filas


# ---------------------------------------------------------------------------
# Titular
# ---------------------------------------------------------------------------

def titular(fichas: dict[str, dict], valores: dict[str, dict], canarias: set[str]) -> str:
    """La frase del día a partir de las ciudades (la fecha la pone la página).

    Prioridad: lluvia fuerte, temperaturas raras para la fecha, heladas,
    lluvia moderada y, si no pasa nada, la máxima más alta de la Península.

    Args:
        fichas:   {ciudad: ficha_ciudad(...)}
        valores:  {ciudad: {"max", "min", "lluvia", "max_dif", "min_dif"}} sin redondear
        canarias: ciudades de Canarias (fuera de las comparaciones con lo normal)
    """
    def prob(c):     # sin ensemble, la lluvia del determinista se da por segura
        p = fichas[c].get("prob_lluvia")
        return 100 if p is None else p

    lluvia = sorted(((v["lluvia"], c) for c, v in valores.items() if prob(c) >= 60), reverse=True)
    if lluvia and lluvia[0][0] >= 30:
        mm, c = lluvia[0]
        return f"Día de lluvia: hasta {mm:.0f} litros por metro cuadrado en {c}"

    difs = [(v[k], c, k) for c, v in valores.items()
            for k in ("max_dif", "min_dif") if v.get(k) is not None]
    if difs:
        calor, frio = max(difs), min(difs)
        if calor[0] >= 3 and calor[0] >= -frio[0]:
            a, c, k = calor
            v = valores[c][k[:3]]
            if k == "max_dif":
                return f"{c} llegará a {v:.0f} grados, {a:.0f} por encima de lo normal"
            return f"Noche cálida: {c} no bajará de {v:.0f} grados, {a:.0f} más de lo normal"
        if frio[0] <= -3:
            a, c, k = frio
            v = valores[c][k[:3]]
            if k == "max_dif":
                return f"{c} no pasará de {v:.0f} grados, {-a:.0f} menos de lo normal"
            return f"Frío de madrugada: {c} bajará a {v:.0f} grados, {-a:.0f} menos de lo normal"

    peninsula = {c: v for c, v in valores.items() if c not in canarias}
    if peninsula:
        helada = min(peninsula, key=lambda c: peninsula[c]["min"])
        if peninsula[helada]["min"] <= -2:
            return f"Heladas: {helada} bajará a {abs(peninsula[helada]['min']):.0f} grados bajo cero"

    if lluvia and lluvia[0][0] >= 10:
        (mm, c), *resto = lluvia
        otra = f" y {resto[0][1]}" if resto and resto[0][0] >= 10 else ""
        return f"Lluvia en {c}{otra}: hasta {mm:.0f} litros por metro cuadrado"

    if peninsula:
        c = max(peninsula, key=lambda c: peninsula[c]["max"])
        cerca = " para la fecha" if difs else ""
        return f"Temperaturas normales{cerca}: máximas de hasta {peninsula[c]['max']:.0f} grados en {c}"
    return "El tiempo en España"


# ---------------------------------------------------------------------------
# Documento de cada día y emisión
# ---------------------------------------------------------------------------

def cargar_tablas() -> tuple[list[dict], list, list[dict]]:
    """Ciudades, celdas de los puntos del mapa y celdas de los municipios.

    Las de los municipios (datos_fijos/celdas.json, de herramientas/
    preparar_tablas.py) llevan su zona y sus normales; si aún no existen, el
    módulo funciona solo con las ciudades.
    """
    ciudades = json.loads((FIJOS / "ciudades.json").read_text(encoding="utf-8"))["ciudades"]
    celdas = json.loads((FIJOS / "puntos.json").read_text(encoding="utf-8"))["celdas"]
    try:
        zonas = json.loads((FIJOS / "celdas.json").read_text(encoding="utf-8"))["celdas"]
    except FileNotFoundError:
        zonas = []
    return ciudades, celdas, zonas


def huella_tablas() -> str | None:
    """La marca de las tablas de municipios (la pone herramientas/preparar_tablas.py).

    Va en cada archivo de zona: la página no usa un archivo hecho con otras
    tablas, porque el número de cada celda podría significar otra cosa.
    """
    try:
        return json.loads((FIJOS / "celdas.json").read_text(encoding="utf-8")).get("tablas")
    except FileNotFoundError:
        return None


_DIAS_CORTOS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def documento_dia(dia: date, prev: Prevision, ens: dict | None, ciudades: list[dict]) -> dict:
    """La previsión de un día a partir de la ya extraída (sin red ni disco)."""
    doy = dia_del_ano(dia)
    fichas, valores, canarias = {}, {}, set()
    for k, c in enumerate(ciudades):
        nombre, corr = c["nombre"], c["correccion"]
        if c["lat"] < 30:
            canarias.add(nombre)
        normal = None
        if c.get("normal_max") is not None:
            normal = (c["normal_max"][doy] + corr, c["normal_min"][doy] + corr)
        tmax = float(prev.ciudades["max"][k]) + corr
        tmin = float(prev.ciudades["min"][k]) + corr
        lluvia = float(prev.ciudades["lluvia"][k])
        e = None
        if ens is not None:
            e = {"max": ens["max"][:, k] + corr, "min": ens["min"][:, k] + corr,
                 "lluvia": ens["lluvia"][:, k]}
        f = ficha_ciudad(tmax, tmin, lluvia, normal, e)
        f["horas"] = filas_horas(prev.horas, prev.horas_t[:, k] + corr, prev.horas_mm[:, k],
                                 None if ens is None else ens["franjas"][:, :, k])
        fichas[nombre] = f
        valores[nombre] = {"max": tmax, "min": tmin, "lluvia": lluvia,
                           "max_dif": None if normal is None else tmax - normal[0],
                           "min_dif": None if normal is None else tmin - normal[1]}
    return {
        "fecha": dia.isoformat(),
        "dia": dia_texto(dia),
        "corto": f"{_DIAS_CORTOS[dia.weekday()]} {dia.day}",
        "titular": titular(fichas, valores, canarias),
        "con_ensemble": ens is not None,
        "puntos": {
            "max": [int(round(x)) for x in prev.puntos["max"]],
            "min": [int(round(x)) for x in prev.puntos["min"]],
            "lluvia": [round(float(x), 1) for x in prev.puntos["lluvia"]],
        },
        "ciudades": fichas,
    }


_SEGURIDAD = {"alta": "a", "media": "m", "baja": "b"}


def celda_dia(k: int, prev: Prevision, ens: dict | None, normal: tuple | None) -> list:
    """La previsión de una celda en un día, en forma compacta (sin corregir por altitud).

    [máx, mín, lluvia, dif. máx, dif. mín, horquilla de la máx (bajo, alto),
     de la mín (bajo, alto), seguridad, prob. de lluvia, prob. de lluvia fuerte,
     temperaturas cada 3 h, probabilidades cada 3 h, litros cada 3 h]

    La horquilla va como distancias al valor central (p50 − p10 y p90 − p50):
    así la página la aplica a la temperatura ya corregida de cada municipio. La
    diferencia con lo normal es celda contra celda, igual para todos los
    municipios de la celda.
    """
    def r1(v):
        return None if v is None or np.isnan(v) else round(float(v), 1)

    x = float(prev.ciudades["max"][k])
    n = float(prev.ciudades["min"][k])
    dif_x = None if normal is None else round(x - normal[0])
    dif_n = None if normal is None else round(n - normal[1])
    horq, seg, prob, prob_f = [None] * 4, None, None, None
    probs = [None] * len(prev.horas)
    if ens is not None:
        qx = np.nanpercentile(ens["max"][:, k], [10, 50, 90])
        qn = np.nanpercentile(ens["min"][:, k], [10, 50, 90])
        horq = [r1(qx[1] - qx[0]), r1(qx[2] - qx[1]), r1(qn[1] - qn[0]), r1(qn[2] - qn[1])]
        seg = _SEGURIDAD[confianza(max(qx[2] - qx[0], qn[2] - qn[0]))]
        prob = int(round(100 * np.mean(ens["lluvia"][:, k] >= LLUVIA_MIN)))
        prob_f = int(round(100 * np.mean(ens["lluvia"][:, k] >= LLUVIA_FUERTE)))
        franjas = ens["franjas"][:, :, k]
        probs = [None if np.all(np.isnan(franjas[:, h]))
                 else int(round(100 * np.mean(franjas[:, h] >= LLUVIA_FRANJA)))
                 for h in range(franjas.shape[1])]
    return [r1(x), r1(n), r1(prev.ciudades["lluvia"][k]), dif_x, dif_n,     # 0-4
            *horq, seg, prob, prob_f,                                        # 5-11
            [r1(t) for t in prev.horas_t[:, k]],                             # 12
            probs,                                                           # 13
            [r1(mm) for mm in prev.horas_mm[:, k]]]                          # 14


def emision(primer: date, run: datetime, dias: list[dict]) -> dict:
    """El JSON de una emisión: el día del shot y los siguientes, de una misma pasada."""
    return {
        "version": VERSION,
        "fecha": primer.isoformat(),
        "pasada": run.strftime("%Y-%m-%dT%H:00Z"),
        "pasada_texto": f"{run.hour:02d} UTC del {run.day}/{run.month}",
        "generado": datetime.now(TZ).isoformat(timespec="minutes"),
        "dias": dias,
        "enlace": None,
    }


def pasada_de(destino: Path) -> datetime | None:
    """La pasada con la que se hizo una emisión ya escrita (None si no hay o no se lee)."""
    try:
        doc = json.loads(destino.read_text(encoding="utf-8"))
        return datetime.strptime(doc["pasada"], "%Y-%m-%dT%H:00Z")
    except Exception:          # noqa: BLE001
        return None


def dias_cubiertos(run: datetime, primer: date, n_dias: int = DIAS_EMISION) -> list[date]:
    """Los días seguidos desde `primer` que cubre la pasada (hasta el paso 144)."""
    dias = []
    for k in range(n_dias):
        d = primer + timedelta(days=k)
        try:
            ventana(run, d)
        except ValueError:
            break
        dias.append(d)
    return dias


def esta_entera(destino: Path, con_ensemble: bool = True, n_dias: int = DIAS_EMISION) -> bool:
    """¿Tiene la emisión escrita todos los días que da su pasada, y con ensemble?

    Una descarga que falla a medias puede dejarla corta o sin probabilidades;
    entonces hay que volver a intentarlo aunque la pasada sea la misma.
    """
    doc = json.loads(destino.read_text(encoding="utf-8"))
    if "dias" not in doc:          # las primeras (versión 1) solo tenían un día
        return True
    run, primer = pasada_de(destino), date.fromisoformat(doc["fecha"])
    return (len(doc["dias"]) >= len(dias_cubiertos(run, primer, n_dias))
            and (not con_ensemble or all(d.get("con_ensemble") for d in doc["dias"])))


def generar_emision(primer: date, pasada: datetime | None = None, salida: Path = DATOS,
                    con_ensemble: bool = True, n_dias: int = DIAS_EMISION,
                    forzar: bool = False, publicada=None) -> Path:
    """Descarga, calcula y escribe la emisión que empieza en `primer`. Devuelve su ruta.

    Usa la pasada publicada más reciente que cubra `primer` y llega hasta donde
    esa pasada dé datos cada 3 h (seis días con la de las 00, cinco con la de
    las 12). Si ya hay una emisión de esa fecha con esa pasada o con una más
    nueva, no hace nada (salvo con forzar): así se puede mirar a menudo. Si la
    que hay se quedó a medias, se rehace.

    Raises:
        RuntimeError si no hay datos, o si faltan días o ensemble y la emisión
        que ya estaba sí está entera: vale más la anterior que una a medias.
    """
    destino = salida / f"{primer:%Y-%m-%d}.json"
    if pasada:
        candidatas = [pasada]
    else:
        publicada = publicada or pasada_publicada
        candidatas = [r for r in pasadas_candidatas(primer) if publicada(r)]
    if not candidatas:
        raise ValueError(f"Ninguna pasada publicada cubre el {primer:%d/%m/%Y}.")
    ciudades, celdas, zonas = cargar_tablas()
    carpeta_zonas = salida / f"{primer:%Y-%m-%d}" / "z"
    previa = pasada_de(destino)
    completa = not zonas or carpeta_zonas.is_dir()
    previa_entera = previa is not None and esta_entera(destino, con_ensemble, n_dias)
    if not forzar and completa and previa is not None and (
            previa > candidatas[0] or (previa == candidatas[0] and previa_entera)):
        logger.info(f"{destino.name}: ya está con la pasada de las {previa:%H} UTC del "
                    f"{previa:%d/%m}; no hay nada nuevo")
        return destino
    # Se extrae a la vez en las ciudades y en las celdas de los municipios.
    nodos = [c["nodo"] for c in ciudades] + [[z["lat"], z["lon"]] for z in zonas]
    n_c = len(ciudades)
    error = None
    for run in candidatas:
        try:
            primera = determinista(run, primer, celdas, nodos)
            break
        except Exception as e:     # noqa: BLE001 — pasada aún no publicada: la anterior
            logger.warning(f"Pasada {run:%d/%m %H} UTC no disponible: {e}")
            error = e
    else:
        raise RuntimeError(f"No hay ninguna pasada disponible para el {primer:%d/%m}: {error}")

    cubiertos = dias_cubiertos(run, primer, n_dias)
    precargar(run, cubiertos, con_ensemble)
    dias, celdas_dias, horas_dias = [], [], []
    for k, d in enumerate(cubiertos):
        try:
            prev = primera if k == 0 else determinista(run, d, celdas, nodos)
        except Exception as e:     # noqa: BLE001 — se publica lo que haya
            logger.warning(f"{d}: sin datos ({e}); la emisión acaba en el día anterior")
            break
        ens = ensemble(run, d, nodos) if con_ensemble else None
        dias.append(documento_dia(d, prev, ens, ciudades))
        doy = dia_del_ano(d)
        celdas_dias.append([
            celda_dia(n_c + j, prev, ens,
                      None if z.get("normal_max") is None else (z["normal_max"][doy], z["normal_min"][doy]))
            for j, z in enumerate(zonas)])
        horas_dias.append(prev.horas)
        logger.info(f"  {d}: {dias[-1]['titular']}")
    a_medias = len(dias) < len(cubiertos) or (con_ensemble and not all(d["con_ensemble"] for d in dias))
    if a_medias and previa_entera:
        raise RuntimeError(f"la pasada de las {run:%H} UTC del {run:%d/%m} se ha bajado a medias; "
                           f"se deja la emisión de las {previa:%H} UTC del {previa:%d/%m}")
    doc = emision(primer, run, dias)
    salida.mkdir(parents=True, exist_ok=True)
    if zonas:
        escribir_zonas(carpeta_zonas, primer, run, zonas, horas_dias, celdas_dias, huella_tablas())
    destino.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    logger.info(f"{destino.name}: {len(dias)} días (pasada {doc['pasada_texto']})")
    return destino


def escribir_zonas(carpeta: Path, primer: date, run: datetime, zonas: list[dict],
                   horas_dias: list[list[int]], celdas_dias: list[list[list]],
                   tablas: str | None = None) -> None:
    """Un archivo por zona de 2° × 2° con sus celdas: lo que la página descarga al elegir un municipio."""
    if carpeta.exists():
        shutil.rmtree(carpeta)
    carpeta.mkdir(parents=True)
    por_zona: dict[str, dict] = {}
    for j, z in enumerate(zonas):
        por_zona.setdefault(z["zona"], {})[str(j)] = [dia[j] for dia in celdas_dias]
    for zona, celdas in por_zona.items():
        (carpeta / f"{zona}.json").write_text(json.dumps({
            "fecha": primer.isoformat(), "pasada": run.strftime("%Y-%m-%dT%H:00Z"),
            "tablas": tablas, "horas": horas_dias, "celdas": celdas,
        }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    logger.info(f"  {len(por_zona)} zonas con {len(zonas)} celdas de municipios")


DIAS_ZONAS = 14     # los archivos por zona se guardan dos semanas; las emisiones, siempre


def podar_zonas(salida: Path = DATOS, hoy: date | None = None) -> None:
    """Borra los archivos por zona de emisiones de hace más de DIAS_ZONAS días.

    Los shots antiguos siguen funcionando con las 59 ciudades de la emisión;
    al elegir otro municipio, la página usa la ciudad más cercana.
    """
    hoy = hoy or datetime.now(TZ).date()
    for carpeta in salida.glob("????-??-??"):
        try:
            if carpeta.is_dir() and (hoy - date.fromisoformat(carpeta.name)).days > DIAS_ZONAS:
                shutil.rmtree(carpeta)
        except ValueError:
            continue


def escribir_indice(salida: Path = DATOS) -> Path:
    """indice.json: las fechas con datos, para que la página sin fecha elija."""
    salida.mkdir(parents=True, exist_ok=True)
    fechas = []
    for p in salida.glob("????-??-??.json"):
        try:
            fechas.append(date.fromisoformat(p.stem).isoformat())
        except ValueError:
            continue
    destino = salida / "indice.json"
    try:                       # sin cambios, no se toca (y GitHub no hace commit)
        if json.loads(destino.read_text(encoding="utf-8")).get("fechas") == sorted(fechas):
            return destino
    except Exception:          # noqa: BLE001
        pass
    destino.write_text(json.dumps({
        "fechas": sorted(fechas),
        "actualizado": datetime.now(TZ).isoformat(timespec="minutes"),
    }), encoding="utf-8")
    return destino


def limpiar_cache(dias: int = 3) -> None:
    """Borra las descargas de pasadas de hace más de `dias` días (~1,5 GB cada una)."""
    if not CACHE.exists():
        return
    limite = datetime.utcnow() - timedelta(days=dias)
    for carpeta in CACHE.iterdir():
        try:
            if carpeta.is_dir() and datetime.strptime(carpeta.name, "%Y%m%d%H") < limite:
                shutil.rmtree(carpeta, ignore_errors=True)
        except ValueError:
            continue


def dias_de_la_pasada(run: datetime, ahora: datetime | None = None) -> list[date]:
    """Las emisiones que tocan con la pasada `run`.

    Si la pasada cubre hoy entero (la de las 00 UTC), la de hoy y también la de
    mañana: salen de las mismas descargas y así un shot con la fecha de mañana
    siempre tiene datos aunque GitHub llegue tarde. Si no (la de las 12, que
    empieza a media tarde), solo la de mañana; la de hoy se queda como estaba.
    """
    ahora = ahora or datetime.utcnow()
    hoy = ahora.replace(tzinfo=timezone.utc).astimezone(TZ).date()
    try:
        ventana(run, hoy)
        return [hoy, hoy + timedelta(days=1)]
    except ValueError:
        return [hoy + timedelta(days=1)]


def generar(primeros: list[date] | None = None, pasada: datetime | None = None,
            con_ensemble: bool = True, forzar: bool = False) -> list[Path]:
    """Genera las emisiones pedidas o, por defecto, las que tocan con la última pasada publicada.

    Devuelve las emisiones que quedan al día (nuevas o que ya lo estaban); las
    que fallan se registran y no se devuelven.
    """
    if primeros is None:
        pasada = pasada or ultima_pasada_publicada()
        primeros = dias_de_la_pasada(pasada)
        logger.info(f"Pasada de las {pasada:%H} UTC del {pasada:%d/%m}: emisiones del "
                    + " y del ".join(f"{d:%d/%m}" for d in primeros))
    hechos = []
    for d in primeros:
        try:
            hechos.append(generar_emision(d, pasada, con_ensemble=con_ensemble, forzar=forzar))
        except Exception as e:     # noqa: BLE001
            logger.error(f"{d}: {e}")
    escribir_indice()
    podar_zonas()
    limpiar_cache()
    return hechos
