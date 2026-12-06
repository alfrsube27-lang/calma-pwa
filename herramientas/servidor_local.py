"""
Servidor local para probar Calma sin pelear con la caché.

El servidor de Python manda cabeceras que hacen que el navegador (y el
service worker) se queden con los archivos viejos. Para desarrollar eso
es un fastidio: cambias un .js y no se ve. Este manda "no-store" en todo.

Además hace de puente con la API de lenguaje en /api/chat, para poder
afinar el chat SIN desplegar nada en Cloudflare todavía. La clave vive
en una variable de entorno de tu PC: nunca en el código ni en la app.

    setx ANTHROPIC_API_KEY "tu-clave"      (Windows, una sola vez)
    python herramientas/servidor_local.py  (abre una consola nueva después de setx)

Sin la clave el servidor funciona igual; /api/chat responde "sin clave"
y la app se queda con su clasificador local.

Uso:
    python herramientas/servidor_local.py           # puerto 8100
    python herramientas/servidor_local.py 9000      # otro puerto
"""

import json
import os
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

# SDK oficial de Anthropic. Si no está instalado, el servidor funciona
# igual: sirve la app y /api/chat responde "sin-sdk". La app se queda
# con su clasificador local, que es lo que hace de todos modos cuando
# no hay internet.
try:
    import anthropic
except ImportError:
    anthropic = None

RAIZ = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "publico")

# El mismo modelo que usará el Worker cuando despliegues. Cambiarlo aquí
# y en mente.js es lo único que hace falta para probar otro.
#   claude-haiku-5-5   $0.10 / $0.50 por millón de tokens  (el barato)
#   claude-sonnet-5-5  $2.00 / $10.00                      (más listo)
MODELO = os.environ.get("CALMA_MODELO", "claude-haiku-5-5")

# Cuánto esperamos a la API antes de rendirnos y usar lo local
ESPERA = 25

_cliente = None


def cliente():
    """
    El cliente del SDK, creado una sola vez.

    No se le pasa ninguna clave: el SDK la busca solo, en este orden —
    ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, o la sesión de `ant auth
    login`. Así la clave nunca aparece en el código.
    """
    global _cliente
    if _cliente is None and anthropic is not None:
        _cliente = anthropic.Anthropic(timeout=ESPERA, max_retries=1)
    return _cliente


def hay_credencial():
    if anthropic is None:
        return False
    if (os.environ.get("ANTHROPIC_API_KEY") or "").strip():
        return True
    if (os.environ.get("ANTHROPIC_AUTH_TOKEN") or "").strip():
        return True
    # Sesión de `ant auth login`, que el SDK lee de ~/.config/anthropic
    return os.path.isdir(os.path.expanduser("~/.config/anthropic"))


def llamar_api(cuerpo):
    """
    Manda la petición y devuelve (estado, datos).
    Nunca lanza: un fallo aquí tiene que dejar la app funcionando con
    su clasificador local, no romperla.
    """
    if anthropic is None:
        return 503, {"error": "sin-sdk",
                     "detalle": "Falta instalar el SDK: pip install anthropic"}
    if not hay_credencial():
        return 503, {"error": "sin-clave",
                     "detalle": "No hay credencial. Pon ANTHROPIC_API_KEY o usa `ant auth login`."}

    try:
        mensaje = cliente().messages.create(
            model=cuerpo.get("model") or MODELO,
            max_tokens=cuerpo.get("max_tokens") or 1000,
            system=cuerpo.get("system") or anthropic.NOT_GIVEN,
            messages=cuerpo.get("messages") or [],
            # Un chat corto no necesita que el modelo piense mucho, y el
            # esfuerzo es lo que más mueve el gasto dentro de un modelo.
            output_config={"effort": "low"},
        )
        return 200, mensaje.to_dict()

    except anthropic.AuthenticationError:
        print("  [api] la credencial no es válida")
        return 503, {"error": "clave-invalida", "detalle": "La credencial no sirve."}
    except anthropic.RateLimitError:
        print("  [api] límite de peticiones")
        return 429, {"error": "muchas-peticiones"}
    except anthropic.APIStatusError as e:
        print(f"  [api] HTTP {e.status_code}: {str(e)[:300]}")
        return 502, {"error": "api", "estado": e.status_code, "detalle": str(e)[:400]}
    except anthropic.APIConnectionError as e:
        print(f"  [api] sin conexión: {e}")
        return 502, {"error": "red", "detalle": str(e)[:300]}
    except Exception as e:                      # nada puede tumbar el servidor
        print(f"  [api] {type(e).__name__}: {e}")
        return 502, {"error": "inesperado", "detalle": str(e)[:300]}


class SinCache(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=RAIZ, **kwargs)

    # ───────── Puente con la API ─────────

    def do_POST(self):
        if self.path.rstrip("/") != "/api/chat":
            self.send_error(404, "No existe")
            return

        try:
            largo = int(self.headers.get("Content-Length") or 0)
            entrada = json.loads(self.rfile.read(largo).decode("utf-8")) if largo else {}
        except Exception:
            self.responder(400, {"error": "cuerpo-invalido"})
            return

        estado, datos = llamar_api(entrada)
        self.responder(estado if estado in (200, 503) else 502, datos)

    def responder(self, estado, datos):
        cuerpo = json.dumps(datos).encode("utf-8")
        self.send_response(estado)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    # ───────── Cabeceras ─────────

    def end_headers(self):
        # Nada de caché: siempre la última versión del archivo
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        # La app es privada aunque sea en local
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        super().end_headers()

    def log_message(self, formato, *args):
        # Solo mostramos los errores, no cada archivo servido
        if args and str(args[1]).startswith(("4", "5")):
            super().log_message(formato, *args)


def main():
    puerto = int(sys.argv[1]) if len(sys.argv) > 1 else 8100
    # Cadena vacía = todas las interfaces, igual que `python -m http.server`.
    # Atarlo solo a 127.0.0.1 falla en Windows cuando "localhost" resuelve a IPv6.
    #
    # ThreadingHTTPServer y no HTTPServer: con un solo hilo, una conexión
    # que el navegador deja abierta (keep-alive) bloquea todo el servidor.
    servidor = ThreadingHTTPServer(("", puerto), SinCache)
    print(f"Calma en http://localhost:{puerto}  (sin cache)")
    if anthropic is None:
        print("API de lenguaje: apagada (falta el SDK).")
        print("  Para encenderla:  pip install anthropic")
    elif hay_credencial():
        print(f"API de lenguaje: lista, modelo {MODELO}")
    else:
        print("API de lenguaje: apagada (sin credencial).")
        print("  Para encenderla:  ant auth login   (o pon ANTHROPIC_API_KEY)")
    print("  Sin ella la app funciona igual, con su clasificador local.")
    print("Ctrl+C para parar")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.")


if __name__ == "__main__":
    main()
