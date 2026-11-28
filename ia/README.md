# DataRetail 360 · API Text-to-SQL

API FastAPI que traduce preguntas de negocio a SQL con Gemini, valida el SQL con sqlglot (allowlist de tablas, columnas y funciones) y lo ejecuta en modo solo lectura sobre Neon (`retail_dw.dw`).

## Estructura

| Archivo | Contenido |
|---|---|
| `api/app.py` | API FastAPI (endpoints, código de acceso, límites de uso, CORS) |
| `dr360_nlq.py` | Motor: diccionario semántico, validador SQL, conexión de solo lectura, Gemini, verificador de cifras |
| `requirements.txt` | Dependencias de producción |
| `api/requirements.txt` | Dependencias de desarrollo (incluye `pytest` y `httpx`) |
| `.python-version` | Python 3.13 |
| `test_validador.py`, `test_controles.py`, `api/test_api.py` | Pruebas |

Detalle de endpoints y controles: [`api/README.md`](api/README.md).

## Despliegue en Render

| Campo | Valor |
|---|---|
| Root Directory | `ia` |
| Runtime | Python 3 (versión desde `.python-version`) |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `python api/app.py` |
| Health Check Path | `/salud` |

Variables de entorno (configurarlas como secretas en Render, nunca en el repositorio):

| Variable | Obligatoria | Uso |
|---|---|---|
| `GEMINI_API_KEY` | Sí | Gemini |
| `NEON_HOST`, `NEON_DATABASE`, `NEON_USER`, `NEON_PASSWORD` | Sí | Neon (usuario de solo `SELECT`) |
| `DR360_CODIGO_ACCESO` | Sí (modo público) | Código de acceso compartido; la API no arranca sin él cuando existe `PORT` |
| `DR360_CODIGO_EXPIRA` | No | Fecha `AAAA-MM-DD` de vencimiento del código |
| `DR360_CORS_ORIGINS` | No | Orígenes permitidos, separados por coma (por defecto `null`) |
| `NEON_SSLMODE` | No | Por defecto `verify-full` con la cadena de `certifi` |

## Local

```
pip install -r api/requirements.txt
python api/app.py                 # muestra un código de sesión en consola
python -m pytest -q               # desde la carpeta ia
```

Localmente, las variables pueden ir en un `.env` en la raíz del repositorio (excluido por `.gitignore`).
