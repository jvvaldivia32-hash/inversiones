import datetime
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fintual_diario
from sources import fintual

AHORA = datetime.datetime(2026, 12, 2, 13, 13, tzinfo=datetime.timezone.utc)


def _correr(tmp_path, monkeypatch, daily, goals=None, error=None):
    ruta = tmp_path / "daily.json"
    ruta.write_text(json.dumps(daily), encoding="utf-8")
    monkeypatch.setattr(fintual_diario, "RUTA_DAILY", ruta)
    monkeypatch.setattr(fintual_diario, "cargar_env", lambda _: None)

    class _Fecha(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return AHORA

    monkeypatch.setattr(fintual_diario.datetime, "datetime", _Fecha)

    def _goals(email, token):
        if error:
            raise fintual.FintualError(error)
        return goals

    monkeypatch.setattr(fintual, "obtener_goals", _goals)
    fintual_diario.main()
    return json.loads(ruta.read_text(encoding="utf-8"))


def test_falla_queda_en_errores_y_no_es_silenciosa(tmp_path, monkeypatch):
    daily = _correr(tmp_path, monkeypatch, {"errores": ["feed X caído"]}, error="Fintual /goals respondió 401")
    assert daily["fintual_error"]["desde"].startswith("2026-12-02")
    assert "401" in daily["fintual_error"]["mensaje"]
    assert daily["errores"][0] == "feed X caído"
    assert daily["errores"][1].startswith("Fintual:")
    assert "fintual" not in daily


def test_falla_repetida_conserva_desde_y_no_duplica(tmp_path, monkeypatch):
    previo = {
        "errores": ["Fintual: viejo"],
        "fintual_error": {"mensaje": "Fintual: viejo", "desde": "2026-08-14T13:13:00+00:00"},
    }
    daily = _correr(tmp_path, monkeypatch, previo, error="401")
    assert daily["fintual_error"]["desde"] == "2026-08-14T13:13:00+00:00"
    assert "2026-08-14" in daily["fintual_error"]["mensaje"]
    assert sum(e.startswith("Fintual:") for e in daily["errores"]) == 1


def test_exito_limpia_el_error(tmp_path, monkeypatch):
    previo = {"fintual_error": {"mensaje": "Fintual: viejo", "desde": "2026-08-14"}}
    goals = [{"nombre": "Meta", "saldo": 1000}]
    daily = _correr(tmp_path, monkeypatch, previo, goals=goals)
    assert "fintual_error" not in daily
    assert daily["fintual"]["saldo_total"] == 1000
