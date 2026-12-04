"""Orquestador del portafolio real de Fintual — corre diario, no cada hora como
main.py: el valor cuota de un fondo mutuo chileno se actualiza una vez al día, pegarle
más seguido es ruido. Ver .github/workflows/fintual_diario.yml.
"""

import datetime
import json
import os
from pathlib import Path

from env import cargar_env
from sources import fintual

RAIZ_REPO = Path(__file__).resolve().parent.parent
RUTA_DAILY = RAIZ_REPO / "data" / "daily.json"


# Falla de Fintual que sobrevive entre corridas. No se escribe directo en
# `daily["errores"]` porque main.py lo reescribe entero cada hora y el aviso duraría
# minutos; main.py lo vuelve a sumar a `errores` en cada corrida mientras exista.
# Antes el 401 solo quedaba en el log de Actions con el run en verde (111 días seguidos
# sin que nadie lo viera, ver CLAUDE.md punto 10).
CLAVE_ERROR = "fintual_error"


def construir_fintual(ahora: datetime.datetime) -> tuple[dict | None, str | None]:
    """({"goals", "saldo_total", "actualizado"}, None) con datos reales, o (None, motivo)
    si falló — quien llama decide si conserva el valor anterior (mismo criterio de
    degradación que banco_central.py/radar_semanal.py)."""
    email = os.environ.get("FINTUAL_USER_EMAIL", "")
    token = os.environ.get("FINTUAL_USER_TOKEN", "")
    try:
        goals = fintual.obtener_goals(email, token)
    except fintual.FintualError as e:
        print(f"  Fintual no se pudo actualizar ({e})")
        return None, str(e)

    return {
        "goals": goals,
        "saldo_total": sum(g["saldo"] for g in goals if g["saldo"] is not None),
        "actualizado": ahora.isoformat(),
    }, None


def _registrar_error(daily: dict, motivo: str | None, ahora: datetime.datetime) -> None:
    """Deja la falla en `daily.json` (y visible al pie de la app). `desde` se conserva
    mientras siga fallando, para que se note cuánto lleva roto."""
    previo = daily.get(CLAVE_ERROR) or {}
    desde = previo.get("desde", ahora.isoformat())
    mensaje = f"Fintual: sin saldo nuevo ({motivo or 'error desconocido'}), falla desde {desde[:10]}"
    daily[CLAVE_ERROR] = {"mensaje": mensaje, "desde": desde}
    errores = daily.setdefault("errores", [])
    errores[:] = [e for e in errores if not e.startswith("Fintual:")] + [mensaje]


def main() -> None:
    cargar_env(RAIZ_REPO / ".env")
    ahora = datetime.datetime.now(datetime.timezone.utc)

    for clave in ("FINTUAL_USER_EMAIL", "FINTUAL_USER_TOKEN"):
        estado = "detectada" if os.environ.get(clave) else "no seteada"
        print(f"{clave}: {estado}")

    print("Actualizando portafolio de Fintual...")
    daily = json.loads(RUTA_DAILY.read_text(encoding="utf-8"))
    anterior = daily.get("fintual")

    nuevo, error = construir_fintual(ahora)
    if nuevo is not None:
        daily["fintual"] = nuevo
        daily.pop(CLAVE_ERROR, None)
        print(f"  {len(nuevo['goals'])} goals, saldo total {nuevo['saldo_total']}")
    else:
        if anterior is not None:
            print("  se conserva el valor anterior")
            daily["fintual"] = anterior
        else:
            print("  sin valor anterior tampoco — daily.json queda sin la clave 'fintual'")
        _registrar_error(daily, error, ahora)

    RUTA_DAILY.write_text(json.dumps(daily, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("data/daily.json actualizado.")


if __name__ == "__main__":
    main()
