# López Fit

Requiere Python 3.11 o posterior. Instala las dependencias con `python3 -m pip install -r requirements.txt` y ejecuta `python3 server.py`. Abre `http://127.0.0.1:3000`.

El usuario inicial del entrenador es `Entrenador01`. Para indicar su clave en el primer arranque, configura `LOPEZ_FIT_COACH_PASSWORD` con al menos 12 caracteres. Si omites la variable, el servidor genera una clave y la deja en `state/coach-login.txt`. Guarda ese archivo en un lugar privado.

Los alumnos de la versión HTML conservan el acceso anterior. Tanto el usuario como la clave quedan disponibles en el panel después de que entren por primera vez con esta versión o de que el entrenador les asigne nuevas credenciales.

Para usarlo con alumnos, aloja el servidor de Python detrás de un proxy HTTPS que fije `X-Forwarded-Proto: https`. Configura `HOST` y `PORT` según el alojamiento y conserva `LOPEZ_FIT_STATE` en almacenamiento persistente. Haz copia de seguridad de la base de datos y de la clave de cifrado. Sirve la aplicación en la raíz del dominio.

En Safari, abre el sitio y elige Compartir → Agregar a pantalla de inicio. La sesión dura hasta un año con los datos del sitio intactos. Cerrar sesión o cambiar las credenciales de un alumno invalida el acceso correspondiente.
