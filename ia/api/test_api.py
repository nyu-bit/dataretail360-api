"""Pruebas automatizadas de la API (pytest). Gemini se sustituye por dobles de prueba explícitos.

  python -m pytest ia/api/test_api.py -q
La prueba de integración con Neon real se omite si no hay credenciales NEON_* en el entorno.
"""
import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app as api  # noqa: E402
import dr360_nlq as motor  # noqa: E402

CODIGO = "codigo-de-prueba-123"
SQL_OK = ("SELECT c.canal_nombre AS canal, SUM(v.total) AS ingresos FROM dw.fact_ventas v "
          "JOIN dw.dim_canal c ON c.canal_sk = v.canal_sk GROUP BY c.canal_nombre")
SECRETO_FALSO = "AIzaSECRETO-NO-DEBE-APARECER"


class ServicioFalso:
    """Doble de prueba: NO es Gemini ni Neon. Registra lo que recibe."""

    def __init__(self, sql=SQL_OK, puede=True, falla_gemini=False, falla_bd=False, falla_narrativa=False):
        self.sql, self.puede = sql, puede
        self.falla_gemini, self.falla_bd, self.falla_narrativa = falla_gemini, falla_bd, falla_narrativa
        self.sql_ejecutado = []

    def generar_sql(self, pregunta):
        if self.falla_gemini:
            raise RuntimeError(f"fallo con clave {SECRETO_FALSO}")
        return {"datos": {"puede_responder": self.puede, "sql": self.sql if self.puede else "",
                          "supuestos": ["Ingresos registrados"], "motivo_si_no_puede": "" if self.puede else "Sin costos"},
                "modelo_respuesta": "doble-de-prueba"}

    def ejecutar(self, sql, validacion):
        if self.falla_bd:
            raise RuntimeError(f"password={SECRETO_FALSO}")
        self.sql_ejecutado.append(sql)
        return ({"ok": True, "columnas": ["canal", "ingresos"],
                 "filas": [{"canal": "TIENDA", "ingresos": 100}, {"canal": "WEB", "ingresos": 120}],
                 "n_filas": 2, "truncado": False}, {"ventas": 3680})

    def narrar(self, pregunta, sql, resultado, corte, controles=None):
        self.controles_recibidos = controles
        if self.falla_narrativa:
            raise RuntimeError("timeout")
        return {"datos": {"hay_problema": False, "problema": "WEB 120 y TIENDA 100.", "evidencia": ["WEB 120", "TIENDA 999"],
                          "hipotesis": [], "accion": [], "kpi_seguimiento": {"nombre": "x", "formula": "y", "linea_base": ""},
                          "limitaciones": []}}


def cliente(servicio=None, **kw):
    app = api.crear_app(servicio=servicio or ServicioFalso(), estado=api.Estado(CODIGO), origenes_cors=["null"], **kw)
    return TestClient(app)


H = {"X-DR360-Codigo": CODIGO}


def test_salud_sin_autenticacion_y_sin_datos_sensibles():
    r = cliente().get("/salud")
    assert r.status_code == 200 and r.json()["estado"] == "ok"
    assert CODIGO not in r.text


def test_requiere_codigo():
    c = cliente()
    assert c.post("/consultar", json={"pregunta": "Ingresos por canal"}).status_code == 401
    assert c.post("/consultar", json={"pregunta": "Ingresos por canal"}, headers={"X-DR360-Codigo": "malo"}).status_code == 401


def test_bloqueo_tras_intentos_fallidos():
    c = cliente()
    codigos = [c.get("/sesion", headers={"X-DR360-Codigo": "x"}).status_code for _ in range(7)]
    assert codigos[:5] == [401] * 5 and codigos[-1] == 429


def test_codigo_expirado():
    est = api.Estado(CODIGO)
    est.codigo_expira = time.time() - 1
    c = TestClient(api.crear_app(servicio=ServicioFalso(), estado=est, origenes_cors=[]))
    assert c.get("/sesion", headers=H).status_code == 401


def test_consultar_devuelve_id_y_sql_validado():
    r = cliente().post("/consultar", json={"pregunta": "Ingresos por canal"}, headers=H).json()
    assert r["estado"] == "PENDIENTE_APROBACION" and r["valido"] and r["id"] and r["sql"] == SQL_OK
    assert r["tablas"] == ["dw.dim_canal", "dw.fact_ventas"]


def test_consultar_rechaza_sql_peligroso_sin_emitir_id():
    r = cliente(ServicioFalso(sql="DELETE FROM dw.fact_ventas")).post(
        "/consultar", json={"pregunta": "Borra todo"}, headers=H).json()
    assert r["estado"] == "RECHAZADO_POR_VALIDADOR" and r["id"] is None and r["errores"]


def test_consultar_pregunta_no_respondible():
    r = cliente(ServicioFalso(puede=False)).post("/consultar", json={"pregunta": "Margen por categoría"}, headers=H).json()
    assert r["estado"] == "NO_RESPONDIBLE" and r["id"] is None and r["motivo"]


def test_ejecutar_flujo_completo_y_uso_unico():
    srv = ServicioFalso()
    c = cliente(srv)
    ident = c.post("/consultar", json={"pregunta": "Ingresos por canal"}, headers=H).json()["id"]
    r = c.post("/ejecutar", json={"id": ident}, headers=H)
    assert r.status_code == 200
    d = r.json()
    assert d["estado"] == "COMPLETADO" and d["n_filas"] == 2 and d["narrativa"]["problema"]
    assert any("999" in s for s in d["cifras_no_trazables"])  # cifra inventada detectada
    assert srv.sql_ejecutado == [SQL_OK]
    assert c.post("/ejecutar", json={"id": ident}, headers=H).status_code == 404  # no reutilizable


def test_ejecutar_ignora_sql_enviado_por_el_cliente():
    srv = ServicioFalso()
    c = cliente(srv)
    ident = c.post("/consultar", json={"pregunta": "Ingresos por canal"}, headers=H).json()["id"]
    c.post("/ejecutar", json={"id": ident, "sql": "DELETE FROM dw.fact_ventas"}, headers=H)
    assert srv.sql_ejecutado == [SQL_OK]


def test_ejecutar_id_inexistente_o_malformado():
    c = cliente()
    assert c.post("/ejecutar", json={"id": "x" * 30}, headers=H).status_code == 404
    assert c.post("/ejecutar", json={"id": "'; DROP TABLE x; --"}, headers=H).status_code == 422


def test_ejecutar_id_expirado(monkeypatch):
    c = cliente()
    ident = c.post("/consultar", json={"pregunta": "Ingresos por canal"}, headers=H).json()["id"]
    real = time.time
    monkeypatch.setattr(api.time, "time", lambda: real() + api.TTL_APROBACION_S + 5)
    monkeypatch.setattr(c.app.state.estado, "codigo_expira", real() + 10 ** 6)
    assert c.post("/ejecutar", json={"id": ident}, headers=H).status_code == 404


def test_limite_por_minuto():
    c = cliente()
    codigos = [c.get("/sesion", headers=H).status_code for _ in range(api.LIMITE_POR_MINUTO + 1)]
    assert codigos[-1] == 429


def test_errores_no_filtran_secretos():
    r1 = cliente(ServicioFalso(falla_gemini=True)).post("/consultar", json={"pregunta": "Ingresos por canal"}, headers=H)
    assert r1.status_code == 502 and SECRETO_FALSO not in r1.text
    c = cliente(ServicioFalso(falla_bd=True))
    ident = c.post("/consultar", json={"pregunta": "Ingresos por canal"}, headers=H).json()["id"]
    r2 = c.post("/ejecutar", json={"id": ident}, headers=H)
    assert r2.status_code == 503 and SECRETO_FALSO not in r2.text


def test_falla_narrativa_devuelve_resultados_con_aviso():
    c = cliente(ServicioFalso(falla_narrativa=True))
    ident = c.post("/consultar", json={"pregunta": "Ingresos por canal"}, headers=H).json()["id"]
    d = c.post("/ejecutar", json={"id": ident}, headers=H).json()
    assert d["estado"] == "COMPLETADO" and d["narrativa"] is None and d["aviso"] and d["n_filas"] == 2


def test_validacion_de_entrada():
    c = cliente()
    assert c.post("/consultar", json={"pregunta": "ab"}, headers=H).status_code == 422
    assert c.post("/consultar", json={"pregunta": "x" * 501}, headers=H).status_code == 422


def test_cors_preflight_origen_null_y_red_privada():
    r = cliente().options("/consultar", headers={
        "Origin": "null", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-dr360-codigo",
        "Access-Control-Request-Private-Network": "true"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "null"
    assert r.headers["access-control-allow-private-network"] == "true"


def test_cors_rechaza_origen_no_autorizado():
    r = cliente().options("/consultar", headers={"Origin": "https://sitio-malicioso.example",
                                                 "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in r.headers


def test_sin_documentacion_publica():
    c = cliente()
    assert c.get("/docs").status_code == 404 and c.get("/openapi.json").status_code == 404


SQL_RANKING = ("SELECT p.nombre AS producto, SUM(v.cantidad) AS unidades_vendidas, SUM(v.cantidad) AS unidades_devueltas, "
               "SUM(v.cantidad) AS tasa_devolucion FROM dw.fact_ventas v JOIN dw.dim_producto p ON p.producto_sk = v.producto_sk "
               "GROUP BY p.nombre ORDER BY tasa_devolucion DESC")


class ServicioRanking(ServicioFalso):
    """Doble de prueba que devuelve un ranking con la primera tasa NULL (caso real reportado)."""

    def __init__(self, filas):
        super().__init__(sql=SQL_RANKING)
        self.filas = filas

    def ejecutar(self, sql, validacion):
        self.sql_ejecutado.append(sql)
        return ({"ok": True, "columnas": ["producto", "unidades_vendidas", "unidades_devueltas", "tasa_devolucion"],
                 "filas": self.filas, "n_filas": len(self.filas), "truncado": False}, {"ventas": 3680})


def test_ranking_con_tasa_null_no_genera_conclusion():
    filas = [{"producto": "A", "unidades_vendidas": 0, "unidades_devueltas": 0, "tasa_devolucion": None},
             {"producto": "B", "unidades_vendidas": 2, "unidades_devueltas": 2, "tasa_devolucion": 1.0}]
    srv = ServicioRanking(filas)
    c = cliente(srv)
    ident = c.post("/consultar", json={"pregunta": "¿Qué productos presentan las mayores tasas de devolución?"}, headers=H).json()["id"]
    d = c.post("/ejecutar", json={"id": ident}, headers=H).json()
    assert d["estado"] == "COMPLETADO" and d["narrativa"] is None
    assert d["aviso"].startswith("Sin conclusión empresarial") and "NULL" in d["aviso"]
    assert d["controles"]["bloqueantes"]
    assert not hasattr(srv, "controles_recibidos")  # no se llamó a la narrativa


def test_ranking_valido_pasa_advertencias_de_muestra_a_la_narrativa():
    filas = [{"producto": "B", "unidades_vendidas": 2, "unidades_devueltas": 2, "tasa_devolucion": 1.0},
             {"producto": "C", "unidades_vendidas": 4, "unidades_devueltas": 2, "tasa_devolucion": 0.5}]
    srv = ServicioRanking(filas)
    c = cliente(srv)
    ident = c.post("/consultar", json={"pregunta": "¿Qué productos presentan las mayores tasas de devolución?"}, headers=H).json()["id"]
    d = c.post("/ejecutar", json={"id": ident}, headers=H).json()
    assert d["narrativa"] is not None and not d["controles"]["bloqueantes"]
    adv = " ".join(srv.controles_recibidos["advertencias"])
    assert "Muestras pequeñas" in adv and "unidades devueltas" in adv
    assert "NULLS LAST" not in adv  # sin NULL en el resultado no hay advertencia (evita falsos positivos)
    assert d["aviso"].startswith("Controles analíticos")


@pytest.mark.skipif(not os.environ.get("NEON_PASSWORD"), reason="Sin credenciales Neon en el entorno")
def test_integracion_neon_real_con_sql_de_referencia():
    """Ejecuta contra Neon (solo lectura) el SQL de referencia del caso 1. Gemini sigue simulado."""
    caso = next(c for c in motor.CASOS_EP5 if c["caso"] == "1_ingresos_sucursal_canal")

    class ServicioNeonReal(api.ServicioReal):
        def generar_sql(self, pregunta):
            return {"datos": {"puede_responder": True, "sql": caso["sql_referencia"], "supuestos": [],
                              "motivo_si_no_puede": ""}, "modelo_respuesta": "doble-de-prueba"}

        def narrar(self, *a):
            return {"datos": None}

    c = cliente(ServicioNeonReal(modelo="sin-gemini"))
    ident = c.post("/consultar", json={"pregunta": caso["pregunta"]}, headers=H).json()["id"]
    d = c.post("/ejecutar", json={"id": ident}, headers=H).json()
    assert d["estado"] == "COMPLETADO" and d["n_filas"] == 6
    total = sum(f["ingresos"] for f in d["filas"])
    assert total == 5816074370  # coincide con la conciliación SQL <-> DAX
    assert d["corte"]["ventas"] == 3680


def test_codigo_desde_entorno_sin_vencimiento():
    c = TestClient(api.crear_app(servicio=ServicioFalso(), estado=api.Estado("codigo-render-largo-123", expira=None),
                                 origenes_cors=["null"]))
    r = c.get("/sesion", headers={"X-DR360-Codigo": "codigo-render-largo-123"})
    assert r.status_code == 200 and r.json()["expira_en_s"] is None


def test_limite_diario_global(monkeypatch):
    monkeypatch.setattr(api, "LIMITE_DIARIO", 2)
    monkeypatch.setattr(api, "LIMITE_POR_MINUTO", 100)
    c = cliente()
    codigos = [c.post("/consultar", json={"pregunta": "Ingresos por canal"}, headers=H).status_code for _ in range(3)]
    assert codigos == [200, 200, 429]
