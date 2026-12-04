import datetime
import json
import os
from pathlib import Path

import alertas
import capm
import resumen_telegram
import riesgo_retorno
import historico
import noticias
import tesis
from env import cargar_env
from sources import banco_central, edgar, metricas_avanzadas, prices, segmentos, tesoro, yahoo
from watchlist import parse_watchlist

RAIZ_REPO = Path(__file__).resolve().parent.parent
RUTA_HISTORICO = RAIZ_REPO / "data" / "historico_precios.json"
RUTA_DAILY = RAIZ_REPO / "data" / "daily.json"
RUTA_TESIS = RAIZ_REPO / "data" / "tesis.json"
RUTA_PAPER = RAIZ_REPO / "data" / "paperinvesting.json"

CLAVES_ESPERADAS = [
    "GEMINI_API_KEY",
    "FINNHUB_KEY",
    "SEC_USER_AGENT",
    "BCCH_API_KEY",
]

INDICES_REFERENCIA = {
    "VOO": "Vanguard S&P 500 ETF",
    "QQQ": "Invesco QQQ (Nasdaq-100)",
    "VTI": "Vanguard Total Stock Market ETF",
}


def _avisar(avisos: list[str], mensaje: str) -> None:
    """Falla parcial que no detiene la corrida pero deja un dato viejo o faltante en la app.
    Antes solo se imprimía en el log de Actions, que nadie mira: la app seguía mostrando el
    valor anterior sin ninguna señal. Ahora además va a `daily.json["errores"]`, que la app
    muestra al pie."""
    print(f"  {mensaje}")
    avisos.append(mensaje)


def _tickers_extra(watchlist: list[str]) -> list[str]:
    """Candidatos del Radar + posiciones del simulador que no están en la watchlist. Antes
    solo el cron semanal del Radar les actualizaba el precio, y si ese fallaba quedaban
    congelados (ORCL estuvo seis semanas quieto en el simulador, mostrando 0%)."""
    daily = json.loads(RUTA_DAILY.read_text(encoding="utf-8"))
    candidatos = [c["ticker"] for c in daily.get("radar", {}).get("candidatos", [])]
    simulador = []
    if RUTA_PAPER.exists():
        simulador = list(json.loads(RUTA_PAPER.read_text(encoding="utf-8")).get("posiciones", {}))
    return [t for t in dict.fromkeys(candidatos + simulador) if t not in watchlist]


def actualizar_precios(
    tickers: list[str], ahora: datetime.datetime, avisos: list[str], tickers_extra: list[str] = ()
) -> tuple[dict, dict]:
    """`cotizaciones` trae también los extra, pero construir_posiciones solo recorre la
    watchlist: los extra no se vuelven cards."""
    hist = historico.cargar(RUTA_HISTORICO)
    cotizaciones = {}

    for ticker in tickers:
        if ticker not in hist:
            print(f"{ticker}: sin historia, sembrando desde Yahoo Finance...")
            backfill = yahoo.descargar_historico(ticker)
            if backfill:
                historico.sembrar(hist, ticker, backfill)
                print(f"  {len(backfill)} días sembrados")
            else:
                print("  Yahoo no devolvió datos — arranca solo con lo que junte Finnhub")

        try:
            cotizacion = prices.obtener_cotizacion(ticker)
            historico.agregar_punto(hist, ticker, ahora, cotizacion["precio"])
            cotizaciones[ticker] = cotizacion
            print(f"{ticker}: {cotizacion['precio']}")
        except prices.FinnhubError as e:
            # Sin cotización nueva, el ticker no entra a `posiciones` esta corrida — mejor
            # que la card vuelva a "pendiente" un rato a que muestre un precio mentiroso.
            print(f"{ticker}: no se pudo actualizar el precio ({e})")
            avisos.append(f"Finnhub: sin precio nuevo de {ticker} (su card queda pendiente)")

    for ticker in tickers_extra:
        if ticker not in hist:
            backfill = yahoo.descargar_historico(ticker)
            if backfill:
                historico.sembrar(hist, ticker, backfill)
        try:
            cotizacion = prices.obtener_cotizacion(ticker)
            historico.agregar_cierre_diario(hist, ticker, ahora, cotizacion["precio"])
            cotizaciones[ticker] = cotizacion
        except prices.FinnhubError as e:
            _avisar(avisos, f"Finnhub: sin precio nuevo de {ticker} (Radar/simulador, queda el anterior: {e})")

    historico.compactar(hist, ahora)
    historico.guardar(RUTA_HISTORICO, hist)
    return hist, cotizaciones


def _fundamentales_anteriores() -> dict[str, dict]:
    daily = json.loads(RUTA_DAILY.read_text(encoding="utf-8"))
    return {
        p["ticker"]: p["fundamentales"] for p in daily.get("posiciones", []) if p.get("fundamentales")
    }


def _obtener_fundamentales(
    ticker: str, cik: str | None, anterior: dict | None, avisos: list[str]
) -> dict | None:
    """Fundamentales reales si hay un filing nuevo, o lo que había antes si EDGAR falla
    o no cambió nada — mismo criterio de degradación que sources/banco_central.py."""
    if cik is None:
        return None
    accession_anterior = anterior.get("_accession") if anterior else None
    try:
        nuevo = edgar.obtener_fundamentales(ticker, cik, accession_anterior)
    except edgar.EdgarError as e:
        print(f"  {ticker}: fundamentales no se pudieron actualizar ({e})")
        avisos.append(f"EDGAR: fundamentales de {ticker} sin actualizar (se muestran los anteriores)")
        return anterior
    return nuevo if nuevo is not None else anterior


def _segmentos_anteriores() -> dict[str, dict]:
    daily = json.loads(RUTA_DAILY.read_text(encoding="utf-8"))
    return {
        p["ticker"]: {
            "segmentos": p["segmentos"],
            "_accession": p.get("_segmentos_accession"),
            "fuente_url": p.get("segmentos_fuente_url"),
        }
        for p in daily.get("posiciones", [])
        if p.get("segmentos") is not None
    }


def _obtener_segmentos(
    ticker: str, cik: str | None, anterior: dict | None, avisos: list[str]
) -> dict | None:
    """Igual que _obtener_fundamentales, pero para el press release del 8-K (Fase 5)."""
    if cik is None:
        return None
    accession_anterior = anterior.get("_accession") if anterior else None
    try:
        nuevo = segmentos.obtener_segmentos(cik, accession_anterior)
    except edgar.EdgarError as e:
        print(f"  {ticker}: segmentos no se pudieron actualizar ({e})")
        avisos.append(f"EDGAR: segmentos de {ticker} sin actualizar (se muestran los anteriores)")
        return anterior
    return nuevo if nuevo is not None else anterior


def _metricas_avanzadas_anteriores() -> dict[str, dict]:
    daily = json.loads(RUTA_DAILY.read_text(encoding="utf-8"))
    return {
        p["ticker"]: p["metricas_avanzadas"]
        for p in daily.get("posiciones", [])
        if p.get("metricas_avanzadas")
    }


def _obtener_metricas_avanzadas(
    ticker: str,
    cik: str | None,
    precio: float,
    hist_ticker: list[dict],
    hist_mercado: list[dict],
    ahora: datetime.datetime,
    fundamentales: dict | None,
    anterior: dict | None,
    avisos: list[str],
) -> dict | None:
    """Extra fuera del plan madre (pedido 2026-08-14): Market Cap, EV, ROE/ROIC/ROCE,
    múltiplos y beta por posición. Mismo criterio de degradación que
    _obtener_fundamentales — si EDGAR falla, se conserva el valor anterior."""
    if cik is None:
        return None
    try:
        balance = edgar.obtener_balance(cik)
    except edgar.EdgarError as e:
        print(f"  {ticker}: métricas avanzadas no se pudieron actualizar ({e})")
        avisos.append(f"EDGAR: métricas avanzadas de {ticker} sin actualizar (se muestran las anteriores)")
        return anterior
    nuevo = metricas_avanzadas.calcular_metricas(
        ticker, fundamentales, balance, precio, hist_ticker, hist_mercado, ahora
    )
    return nuevo if nuevo is not None else anterior


def _cargar_tesis() -> list[dict]:
    if not RUTA_TESIS.exists():
        return []
    return json.loads(RUTA_TESIS.read_text(encoding="utf-8"))


def _guardar_tesis(lista: list[dict]) -> None:
    RUTA_TESIS.write_text(json.dumps(lista, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _es_dato_fresco(nuevo: dict | None, anterior: dict | None) -> bool:
    """True si `nuevo` trae un `_accession` distinto al de `anterior` (o no había
    anterior) — o sea, esta corrida trajo un filing de verdad nuevo, no un valor
    degradado/conservado de la corrida pasada. Fase 7 solo revisa tesis contra datos
    frescos: sin esto, cada corrida horaria repetiría la misma lectura una y otra vez."""
    if nuevo is None:
        return False
    return anterior is None or nuevo.get("_accession") != anterior.get("_accession")


def _revisar_tesis_ticker(
    tesis_lista: list[dict],
    ticker: str,
    ahora: datetime.datetime,
    fundamentales: dict | None,
    fundamentales_frescos: bool,
    segmentos_resultado: dict | None,
    segmentos_frescos: bool,
) -> None:
    """Muta `tesis_lista` in place: agrega una lectura a cada tesis activa de `ticker`
    si hay dato fresco de verdad esta corrida. Una lectura con semáforo rojo cierra la
    tesis como "rota" — el punto entero del rastreador es no dejar que se reescriba
    después de conocer el resultado."""
    if not fundamentales_frescos and not segmentos_frescos:
        return
    for t in tesis_lista:
        if t["ticker"] != ticker or t["estado"] != "activa":
            continue
        lectura = tesis.revisar_tesis(t, ahora, fundamentales, segmentos_resultado)
        if lectura is None:
            continue
        t["lecturas"].append(lectura)
        if lectura["semaforo"] == "rojo":
            t["estado"] = "rota"


def construir_posiciones(
    tickers: list[str],
    hist: dict,
    cotizaciones: dict,
    ahora: datetime.datetime,
    avisos: list[str],
) -> list[dict]:
    fundamentales_anteriores = _fundamentales_anteriores()
    segmentos_anteriores = _segmentos_anteriores()
    avanzadas_anteriores = _metricas_avanzadas_anteriores()
    tesis_lista = _cargar_tesis()

    # Resuelto una sola vez por corrida (no por ticker) — evita pegarle al índice
    # público de la SEC (~10 mil tickers) una vez por hora por cada posición. Antes esto
    # usaba edgar.CIK_POR_TICKER a mano (solo 4 tickers); con resolver_ciks() cualquier
    # ticker nuevo que se agregue a la watchlist queda cubierto sin tocar código.
    try:
        ciks = edgar.resolver_ciks(tickers)
    except edgar.EdgarError as e:
        _avisar(avisos, f"EDGAR no respondió ({e}): fundamentales sin actualizar esta corrida")
        ciks = {}

    hist_mercado = hist.get("VOO", [])

    posiciones = []
    for ticker in tickers:
        if ticker not in cotizaciones:
            continue
        cik = ciks.get(ticker)
        precio = cotizaciones[ticker]["precio"]
        hist_ticker = hist.get(ticker, [])
        posicion = {
            "ticker": ticker,
            "nombre": ticker,
            "precio": precio,
            "var_dia_pct": cotizaciones[ticker]["var_dia_pct"],
            "serie_precio": historico.derivar_rangos(hist_ticker, ahora),
            "riesgo_retorno": riesgo_retorno.calcular(hist_ticker, ahora),
            "noticias": noticias.noticias_ticker(ticker),
        }

        anterior_fund = fundamentales_anteriores.get(ticker)
        fundamentales = _obtener_fundamentales(ticker, cik, anterior_fund, avisos)
        fundamentales_frescos = _es_dato_fresco(fundamentales, anterior_fund)
        if fundamentales is not None:
            posicion["fundamentales"] = fundamentales

        anterior_seg = segmentos_anteriores.get(ticker)
        seg = _obtener_segmentos(ticker, cik, anterior_seg, avisos)
        segmentos_frescos = _es_dato_fresco(seg, anterior_seg)
        if seg is not None:
            posicion["segmentos"] = seg["segmentos"]
            posicion["_segmentos_accession"] = seg["_accession"]
            posicion["segmentos_fuente_url"] = seg["fuente_url"]

        anterior_avanzadas = avanzadas_anteriores.get(ticker)
        avanzadas = _obtener_metricas_avanzadas(
            ticker, cik, precio, hist_ticker, hist_mercado, ahora, fundamentales, anterior_avanzadas,
            avisos,
        )
        if avanzadas is not None:
            posicion["metricas_avanzadas"] = avanzadas

        _revisar_tesis_ticker(
            tesis_lista, ticker, ahora, fundamentales, fundamentales_frescos, seg, segmentos_frescos
        )
        tesis_ticker = [t for t in tesis_lista if t["ticker"] == ticker]
        if tesis_ticker:
            posicion["tesis"] = tesis_ticker

        posiciones.append(posicion)

    _guardar_tesis(tesis_lista)
    return posiciones


def actualizar_referencias(avisos: list[str]) -> dict:
    """Referencias con datos reales de Banco Central (Chile) y Finnhub (índices). Si una
    fuente puntual falla, se conserva el valor que ya estaba en daily.json para ese campo
    en particular — mejor un dato de hace un rato que uno en blanco."""
    daily = json.loads(RUTA_DAILY.read_text(encoding="utf-8"))
    referencias_anteriores = daily.get("referencias", {"indices": [], "chile": {}})

    chile_anterior = referencias_anteriores.get("chile", {})
    chile_nuevo = banco_central.obtener_referencias_chile()
    chile = {**chile_anterior, **chile_nuevo}
    # Solo campos que ya existían: uno recién agregado que nunca tuvo valor no es "viejo".
    # "pib_var_12m"/"pib_periodo" → "pib": un aviso por dato, no uno por campo derivado.
    sin_dato_nuevo = list(
        dict.fromkeys(c.split("_")[0] for c in chile_anterior if c != "fuente" and c not in chile_nuevo)
    )
    if sin_dato_nuevo:
        _avisar(
            avisos,
            f"Banco Central: sin dato nuevo de {', '.join(sin_dato_nuevo)} (se muestra el anterior)",
        )

    indices_anteriores = {i["ticker"]: i for i in referencias_anteriores.get("indices", [])}
    indices = []
    for ticker, nombre in INDICES_REFERENCIA.items():
        try:
            cot = prices.obtener_cotizacion(ticker)
            indices.append(
                {
                    "ticker": ticker,
                    "nombre": nombre,
                    "precio": cot["precio"],
                    "var_dia_pct": cot["var_dia_pct"],
                }
            )
        except prices.FinnhubError:
            _avisar(avisos, f"Finnhub: sin cotización nueva de {ticker} (se muestra la anterior)")
            anterior = indices_anteriores.get(ticker)
            if anterior:
                indices.append(anterior)

    return {"indices": indices, "chile": chile}


def actualizar_sectores(tickers: list[str], avisos: list[str]) -> dict[str, str | None]:
    """Sector de cada ticker para la concentración de cartera. Casi nunca cambia: solo se
    le pregunta a Finnhub por los que todavía no están en daily.json."""
    daily = json.loads(RUTA_DAILY.read_text(encoding="utf-8"))
    sectores = dict(daily.get("sectores", {}))
    for ticker in tickers:
        if ticker in sectores:
            continue
        try:
            sectores[ticker] = prices.obtener_sector(ticker)
        except prices.FinnhubError as e:
            print(f"  {ticker}: sin sector ({e})")  # se reintenta la próxima corrida
    return {t: sectores[t] for t in tickers if t in sectores}


def calcular_capm(hist: dict, tickers: list[str], ahora: datetime.datetime, avisos: list[str]) -> dict | None:
    """CAPM del último año (ver capm.py). Si treasury.gov no responde se usa la tasa de la
    corrida anterior: cambia una vez al día y es de hace un año, no hay apuro."""
    daily = json.loads(RUTA_DAILY.read_text(encoding="utf-8"))
    anterior = daily.get("capm")
    inicio = ahora.date() - datetime.timedelta(days=365)
    try:
        fecha_rf, rf = tesoro.tasa_1a(inicio)
        rf_fecha = fecha_rf.isoformat()
    except tesoro.TesoroError as e:
        if not anterior:
            _avisar(avisos, f"Tesoro EE.UU.: sin tasa libre de riesgo ({e}), CAPM sin calcular")
            return None
        _avisar(avisos, "Tesoro EE.UU.: sin tasa nueva, el CAPM usa la de la corrida anterior")
        rf, rf_fecha = anterior["rf_pct"], anterior["rf_fecha"]
    resultado = capm.calcular(hist, tickers, rf, rf_fecha, ahora)
    if resultado is None:
        _avisar(avisos, "CAPM: no hay un año de historia de VOO para calcularlo")
        return anterior
    return resultado


def _extras_daily(daily: dict, hist: dict, cotizaciones: dict, watchlist: list[str], ahora: datetime.datetime) -> None:
    """Refresca la serie de los candidatos del Radar con el precio de esta hora, y publica
    en `precios_simulador` las posiciones del simulador que no están ni en la watchlist ni
    en el Radar (sin esto, su card quedaba sin precio)."""
    candidatos = daily.get("radar", {}).get("candidatos", [])
    for c in candidatos:
        if c["ticker"] in hist:
            c["serie_precio"] = historico.derivar_rangos(hist[c["ticker"]], ahora)
    if not RUTA_PAPER.exists():
        return
    conocidos = set(watchlist) | {c["ticker"] for c in candidatos}
    extra = []
    for ticker in json.loads(RUTA_PAPER.read_text(encoding="utf-8")).get("posiciones", {}):
        if ticker in conocidos or not hist.get(ticker):
            continue
        precio = cotizaciones.get(ticker, {}).get("precio") or hist[ticker][-1]["valor"]
        extra.append(
            {
                "ticker": ticker,
                "nombre": ticker,
                "precio": precio,
                "serie_precio": historico.derivar_rangos(hist[ticker], ahora),
            }
        )
    daily["precios_simulador"] = extra


def actualizar_daily_json(
    posiciones: list[dict],
    bloques_noticias: tuple[list[dict], list[dict], list[dict]],
    errores_noticias: list[str],
    referencias: dict,
    ahora: datetime.datetime,
    extras: dict | None = None,
) -> None:
    """Reemplaza `posiciones`, `bloques` y `referencias` en data/daily.json con datos
    reales, sin tocar `radar` — esa fase todavía no existe."""
    mundo, chile, actualidad = bloques_noticias
    daily = json.loads(RUTA_DAILY.read_text(encoding="utf-8"))
    daily["posiciones"] = posiciones
    daily["bloques"] = {"mundo": mundo, "chile": chile, "actualidad": actualidad}
    daily["referencias"] = referencias
    # fintual_diario.py corre una vez al día y deja su falla en `fintual_error`; se vuelve
    # a sumar acá porque esta función reescribe `errores` entero cada hora.
    fintual_error = (daily.get("fintual_error") or {}).get("mensaje")
    daily["errores"] = errores_noticias + ([fintual_error] if fintual_error else [])
    daily["generado"] = ahora.isoformat()
    if extras:
        _extras_daily(daily, extras["hist"], extras["cotizaciones"], extras["watchlist"], ahora)
        daily["sectores"] = extras["sectores"]
        if extras["capm"] is not None:
            daily["capm"] = extras["capm"]
    RUTA_DAILY.write_text(
        json.dumps(daily, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def main() -> None:
    cargar_env(RAIZ_REPO / ".env")

    tickers = parse_watchlist(RAIZ_REPO / "watchlist.txt")
    print(f"Watchlist ({len(tickers)}): {', '.join(tickers)}")

    print("Variables de entorno:")
    for clave in CLAVES_ESPERADAS:
        estado = "detectada" if os.environ.get(clave) else "no seteada"
        print(f"  {clave}: {estado}")

    if not os.environ.get("FINNHUB_KEY"):
        print("\nFINNHUB_KEY no está seteada, no se actualizan precios.")
        return

    print("\nActualizando precios...")
    ahora = datetime.datetime.now(datetime.timezone.utc)
    # Fallas parciales de esta corrida (ver _avisar): terminan al pie de la app junto a los
    # feeds caídos, en vez de quedar solo en el log.
    avisos: list[str] = []
    tickers_extra = _tickers_extra(tickers)
    hist, cotizaciones = actualizar_precios(tickers, ahora, avisos, tickers_extra)

    print("\nLeyendo noticias...")
    mundo, chile, actualidad, errores_noticias = noticias.recolectar_bloques()
    print(f"  mundo={len(mundo)} chile={len(chile)} actualidad={len(actualidad)}")
    for e in errores_noticias:
        print(f"  aviso: {e}")

    print("\nActualizando referencias (Banco Central + índices)...")
    referencias = actualizar_referencias(avisos)
    print(f"  chile: {referencias['chile']}")
    print(f"  indices: {[i['ticker'] for i in referencias['indices']]}")

    posiciones = construir_posiciones(tickers, hist, cotizaciones, ahora, avisos)

    print("\nCAPM y sectores...")
    universo = list(dict.fromkeys(tickers + tickers_extra + [capm.MERCADO]))
    extras = {
        "hist": hist,
        "cotizaciones": cotizaciones,
        "watchlist": tickers,
        "sectores": actualizar_sectores(universo, avisos),
        "capm": calcular_capm(hist, universo, ahora, avisos),
    }
    actualizar_daily_json(
        posiciones, (mundo, chile, actualidad), errores_noticias + avisos, referencias, ahora, extras
    )
    print(f"\ndata/daily.json actualizado con {len(posiciones)} posiciones reales.")

    # Al final y no antes: las alertas leen el daily.json que se acaba de escribir, así lo
    # que sale al celular es exactamente lo que va a ver en la app si la abre.
    print("\nRevisando movimientos fuertes...")
    daily = json.loads(RUTA_DAILY.read_text(encoding="utf-8"))
    try:
        alertas.revisar(daily, ahora)
    except Exception as e:
        # El camino de Telegram nunca puede costar la corrida (regla de CLAUDE.md): si esto
        # revienta, el paso de main.py falla y el workflow se saltea el push — o sea que un
        # aviso roto dejaría la app sin actualizar. `telegram.enviar()` ya se traga los
        # errores de red; esto cubre el resto (un dato con forma inesperada, un archivo de
        # estado ilegible) para que el snapshot igual se commitee.
        print(f"  alertas falladas, se sigue igual: {type(e).__name__}: {e}")

    # El resumen de la mañana cuelga de acá y no de un cron propio: GitHub bota los eventos
    # `schedule` de este repo y ese cron llegaba después de que abría el mercado, o no
    # llegaba (ver la nota de VENTANA en resumen_telegram.py). Casi siempre esto no hace
    # nada: manda solo el primer run del día que caiga entre las 07:00 y las 12:00 de Chile.
    print("\nResumen de la mañana...")
    try:
        resumen_telegram.enviar_si_toca(daily, ahora)
    except Exception as e:
        # Mismo criterio que las alertas: un aviso roto nunca puede costar el push del
        # snapshot (regla de CLAUDE.md).
        print(f"  resumen fallado, se sigue igual: {type(e).__name__}: {e}")

    print("\nRangos derivados:")
    for ticker in tickers:
        rangos = historico.derivar_rangos(hist.get(ticker, []), ahora)
        resumen = ", ".join(f"{r}={len(p)}pts" for r, p in rangos.items())
        print(f"  {ticker}: {resumen}")


if __name__ == "__main__":
    main()
