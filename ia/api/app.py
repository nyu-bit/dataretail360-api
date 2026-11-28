"""API de prueba de concepto · Asistente DR360 (Power BI -> API -> Gemini -> Neon).

Reutiliza ia/dr360_nlq.py. Endpoints:
  GET  /salud      estado mínimo (sin datos sensibles)
  POST /consultar  {pregunta}  -> Gemini genera SQL, se valida, se devuelve un id temporal de aprobación
  POST /ejecutar   {id}        -> ejecuta SOLO el SQL guardado en el servidor para ese id; devuelve resultados y narrativa

Autenticación de la PoC: código de sesión aleatorio generado al iniciar la API (se muestra solo en la
consola del operador; nunca en respuestas ni registros). El visual lo pide al usuario y lo mantiene en
memoria. No hay tokens fijos en el visual. Ver ia/api/README.md para límites de este esquema.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import sys
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import dr360_nlq as motor  # noqa: E402

log = logging.getLogger("dr360.api")

TTL_APROBACION_S = int(os.environ.get("DR360_TTL_APROBACION_S", "300"))
TTL_CODIGO_S = int(os.environ.get("DR360_TTL_CODIGO_S", str(8 * 3600)))
LIMITE_POR_MINUTO = int(os.environ.get("DR360_LIMITE_POR_MINUTO", "10"))
LIMITE_DIARIO = int(os.environ.get("DR360_LIMITE_DIARIO", "300"))
LARGO_MINIMO_CODIGO = 16
MAX_PENDIENTES = 100
MAX_FALLOS_CODIGO = 5


# ---------------------------------------------------------------------------
# Servicio (inyectable para pruebas): encapsula Gemini y Neon
# ---------------------------------------------------------------------------
class ServicioReal:
    def __init__(self, modelo: str | None = None):
        self.modelo = modelo or motor.leer_secreto("GEMINI_MODEL", False) or motor.MODELO_POR_DEFECTO
        self._cliente = None

    def _gemini(self):
        if self._cliente is None:
            self._cliente = motor.cliente_gemini()
        return self._cliente

    def generar_sql(self, pregunta: str) -> dict:
        return motor.generar_sql(self._gemini(), pregunta, self.modelo)

    def ejecutar(self, sql: str, validacion: dict) -> tuple[dict, dict]:
        conn = motor.conectar()
        try:
            return motor.ejecutar_sql(conn, sql, validacion), motor.corte_de_datos(conn)
        finally:
            conn.close()

    def narrar(self, pregunta: str, sql: str, resultado: dict, corte: dict, controles: dict | None = None) -> dict:
        return motor.narrar(self._gemini(), pregunta, sql, resultado, corte, self.modelo, controles)


# ---------------------------------------------------------------------------
# Estado en memoria: código de sesión, aprobaciones pendientes, límites
# ---------------------------------------------------------------------------
class Estado:
    def __init__(self, codigo: str | None = None, expira: float | None = -1.0):
        """codigo: código de acceso (si es None se genera uno aleatorio para uso local).
        expira: epoch de vencimiento; -1 = TTL local por defecto; None = sin vencimiento."""
        self.codigo_plano = codigo or secrets.token_urlsafe(9)
        self._codigo_hash = hashlib.sha256(self.codigo_plano.encode()).digest()
        self.codigo_expira = time.time() + TTL_CODIGO_S if expira == -1.0 else expira
        self.pendientes: dict[str, dict] = {}
        self.llamadas: dict[str, deque] = defaultdict(deque)
        self.fallos: dict[str, deque] = defaultdict(deque)
        self.diario: deque = deque()  # límite global de uso de IA en 24 h (protege la cuota de Gemini)
        self.lock = threading.Lock()

    def codigo_valido(self, recibido: str | None) -> bool:
        if not recibido or (self.codigo_expira is not None and time.time() > self.codigo_expira):
            return False
        return hmac.compare_digest(hashlib.sha256(recibido.encode()).digest(), self._codigo_hash)

    def limitar(self, clave: str, bolsa: dict, maximo: int, ventana: float = 60.0) -> bool:
        ahora = time.time()
        with self.lock:
            q = bolsa[clave]
            while q and ahora - q[0] > ventana:
                q.popleft()
            if len(q) >= maximo:
                return False
            q.append(ahora)
            return True

    def guardar_pendiente(self, datos: dict) -> str:
        with self.lock:
            ahora = time.time()
            for k in [k for k, v in self.pendientes.items() if v["expira"] < ahora]:
                del self.pendientes[k]
            if len(self.pendientes) >= MAX_PENDIENTES:
                raise HTTPException(429, "Demasiadas consultas pendientes de aprobación.")
            ident = secrets.token_urlsafe(24)
            self.pendientes[ident] = {**datos, "expira": ahora + TTL_APROBACION_S}
            return ident

    def tomar_pendiente(self, ident: str) -> dict | None:
        with self.lock:  # uso único: se elimina al tomarlo
            p = self.pendientes.pop(ident, None)
        if p and p["expira"] >= time.time():
            return p
        return None


# ---------------------------------------------------------------------------
# Modelos de entrada/salida
# ---------------------------------------------------------------------------
class PeticionConsulta(BaseModel):
    pregunta: str = Field(min_length=5, max_length=500)


class PeticionEjecucion(BaseModel):
    id: str = Field(min_length=20, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")


def crear_app(servicio=None, estado: Estado | None = None, origenes_cors: list[str] | None = None) -> FastAPI:
    app = FastAPI(title="Asistente DR360 · PoC", version=motor.VERSION, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.servicio = servicio or ServicioReal()
    app.state.estado = estado or Estado()
    origenes = origenes_cors if origenes_cors is not None else [
        o.strip() for o in os.environ.get("DR360_CORS_ORIGINS", "null").split(",") if o.strip()]
    app.add_middleware(CORSMiddleware, allow_origins=origenes, allow_methods=["GET", "POST"],
                       allow_headers=["Content-Type", "X-DR360-Codigo"], allow_credentials=False, max_age=600,
                       # Chromium (WebView2) pide este permiso cuando un contexto público llama a 127.0.0.1
                       allow_private_network=True)

    @app.middleware("http")
    async def registro(request: Request, call_next):
        respuesta = await call_next(request)
        respuesta.headers["Cache-Control"] = "no-store"
        log.info("%s %s -> %s | origin=%s", request.method, request.url.path, respuesta.status_code,
                 request.headers.get("origin", "-"))
        return respuesta

    def autenticar(request: Request, x_dr360_codigo: str | None = Header(default=None)) -> str:
        cliente = request.client.host if request.client else "desconocido"
        est: Estado = app.state.estado
        if not est.codigo_valido(x_dr360_codigo):
            if not est.limitar(cliente, est.fallos, MAX_FALLOS_CODIGO):
                raise HTTPException(429, "Demasiados intentos fallidos. Espere un minuto.")
            raise HTTPException(401, "Código de acceso inválido o expirado.")
        if not est.limitar(cliente, est.llamadas, LIMITE_POR_MINUTO):
            raise HTTPException(429, "Límite de consultas por minuto alcanzado.")
        if request.url.path in ("/consultar", "/ejecutar") and not est.limitar(
                "global", {"global": est.diario}, LIMITE_DIARIO, ventana=86400.0):
            raise HTTPException(429, "Se alcanzó el límite diario de consultas del asistente.")
        return cliente

    @app.get("/salud")
    def salud():
        return {"estado": "ok", "servicio": "Asistente DR360", "version": motor.VERSION}

    @app.get("/sesion")
    def sesion(_: str = Depends(autenticar)):
        exp = app.state.estado.codigo_expira
        return {"estado": "autenticado", "expira_en_s": None if exp is None else int(exp - time.time())}

    @app.post("/consultar")
    def consultar(p: PeticionConsulta, _: str = Depends(autenticar)):
        try:
            g = app.state.servicio.generar_sql(p.pregunta.strip())
        except Exception as e:  # noqa: BLE001
            log.warning("Fallo de Gemini en /consultar: %s", type(e).__name__)
            raise HTTPException(502, "El servicio de IA no respondió. Intente nuevamente.") from None
        datos = g.get("datos") or {}
        if "_error" in datos:
            raise HTTPException(502, "La IA devolvió una respuesta no interpretable.")
        sql = (datos.get("sql") or "").strip()
        base = {"pregunta": p.pregunta, "modelo": g.get("modelo_respuesta"),
                "puede_responder": bool(datos.get("puede_responder")) and bool(sql),
                "supuestos": datos.get("supuestos") or [], "motivo": datos.get("motivo_si_no_puede") or "",
                "sql": sql, "id": None, "valido": False, "errores": [], "expira_en_s": None}
        if not base["puede_responder"]:
            base["estado"] = "NO_RESPONDIBLE"
            return base
        val = motor.validar_sql(sql)
        base.update(valido=val["ok"], errores=val["errores"], tablas=val["tablas"], funciones=val["funciones"])
        if not val["ok"]:
            base["estado"] = "RECHAZADO_POR_VALIDADOR"
            return base
        base["id"] = app.state.estado.guardar_pendiente(
            {"sql": sql, "validacion": val, "pregunta": p.pregunta, "modelo": base["modelo"]})
        base["expira_en_s"] = TTL_APROBACION_S
        base["estado"] = "PENDIENTE_APROBACION"
        return base

    @app.post("/ejecutar")
    def ejecutar(p: PeticionEjecucion, _: str = Depends(autenticar)):
        pend = app.state.estado.tomar_pendiente(p.id)
        if not pend:
            raise HTTPException(404, "La aprobación no existe, ya se usó o expiró. Genere la consulta nuevamente.")
        val = motor.validar_sql(pend["sql"])  # revalidación defensiva antes de ejecutar
        if not val["ok"]:
            raise HTTPException(422, "El SQL no superó la revalidación.")
        try:
            resultado, corte = app.state.servicio.ejecutar(pend["sql"], val)
        except Exception as e:  # noqa: BLE001
            log.warning("Fallo de base de datos en /ejecutar: %s", type(e).__name__)
            raise HTTPException(503, "No fue posible consultar el Data Warehouse.") from None
        if not resultado.get("ok"):
            return {"estado": "ERROR_SQL", "sql": pend["sql"], "error": resultado.get("error"),
                    "detalle": resultado.get("detalle")}
        narrativa, aviso, sospechosas = None, None, []
        controles = motor.controles_analiticos(pend["pregunta"], pend["sql"], resultado)
        if controles["bloqueantes"]:
            # Resultado vacío o analíticamente inconsistente: no se produce conclusión empresarial.
            aviso = "Sin conclusión empresarial: " + " ".join(controles["bloqueantes"])
        else:
            try:
                n = app.state.servicio.narrar(pend["pregunta"], pend["sql"], resultado, corte, controles)
                narrativa = n.get("datos")
                if not narrativa or "_error" in narrativa:
                    narrativa, aviso = None, "La IA no devolvió una narrativa interpretable; se muestran solo los resultados."
                else:
                    sospechosas = motor.cifras_no_trazables(narrativa, resultado, corte)
            except Exception as e:  # noqa: BLE001
                log.warning("Fallo de Gemini en narrativa: %s", type(e).__name__)
                aviso = "La IA no respondió para la narrativa; se muestran solo los resultados verificados."
            if controles["advertencias"] and not aviso:
                aviso = "Controles analíticos: " + " ".join(controles["advertencias"])
        return {"estado": "COMPLETADO", "pregunta": pend["pregunta"], "sql": pend["sql"], "modelo": pend["modelo"],
                "columnas": resultado["columnas"], "filas": resultado["filas"][:motor.MAX_FILAS],
                "n_filas": resultado["n_filas"], "truncado": resultado["truncado"], "corte": corte,
                "narrativa": narrativa, "cifras_no_trazables": sospechosas, "aviso": aviso, "controles": controles}

    @app.exception_handler(Exception)
    async def error_generico(request: Request, exc: Exception):  # nunca filtrar detalles internos
        log.error("Error no controlado en %s: %s", request.url.path, type(exc).__name__)
        return JSONResponse(status_code=500, content={"detail": "Error interno."})

    return app


def main():
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    env = Path(__file__).resolve().parents[2] / ".env"
    if env.is_file():
        try:
            from dotenv import load_dotenv
            load_dotenv(env)
        except ImportError:
            pass
    publico = "PORT" in os.environ  # Render (y otros PaaS) definen PORT
    host = os.environ.get("HOST", "0.0.0.0" if publico else "127.0.0.1")
    puerto = int(os.environ.get("PORT") or os.environ.get("DR360_PUERTO", "8360"))
    codigo_env = (os.environ.get("DR360_CODIGO_ACCESO") or "").strip()
    if codigo_env:
        if len(codigo_env) < LARGO_MINIMO_CODIGO:
            raise SystemExit(f"DR360_CODIGO_ACCESO debe tener al menos {LARGO_MINIMO_CODIGO} caracteres.")
        vence = (os.environ.get("DR360_CODIGO_EXPIRA") or "").strip()  # AAAA-MM-DD (fin del día, UTC)
        expira = None
        if vence:
            import datetime as _dt
            expira = _dt.datetime.fromisoformat(vence).replace(tzinfo=_dt.timezone.utc).timestamp() + 86399
        estado = Estado(codigo_env, expira=expira)
        print(f"Asistente DR360 · API en {host}:{puerto} · código de acceso desde DR360_CODIGO_ACCESO"
              f"{' (vence ' + vence + ')' if vence else ' (sin vencimiento)'}", flush=True)
    elif publico:
        raise SystemExit("En modo público defina DR360_CODIGO_ACCESO (variable de entorno secreta).")
    else:
        estado = Estado()
        # Uso local: el código se muestra solo en la consola del operador; no se registra en archivos.
        print("\n" + "=" * 64 + f"\n  Asistente DR360 · API local en http://{host}:{puerto}\n"
              f"  Código de acceso de esta sesión: {estado.codigo_plano}\n"
              f"  (expira en {TTL_CODIGO_S // 3600} h o al detener la API)\n" + "=" * 64 + "\n", flush=True)
    app = crear_app(estado=estado)
    # proxy_headers: detrás del proxy de Render, el límite por cliente usa la IP real (X-Forwarded-For)
    uvicorn.run(app, host=host, port=puerto, log_level="warning", access_log=False,
                proxy_headers=publico, forwarded_allow_ips="*" if publico else "127.0.0.1")


if __name__ == "__main__":
    main()
