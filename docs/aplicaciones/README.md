# Desplegar una aplicación Rust en SVQPanel

Esta guía explica cómo publicar una aplicación Rust (por ejemplo, Laravel Rust)
en un dominio de tipo **Aplicación**, de forma que cada `git push` la compile y
la despliegue sola.

## Cómo funciona

Una aplicación Rust es un programa compilado que se queda siempre en marcha. El
panel lo arranca, lo vigila y pone delante el servidor web con el SSL.

La compilación **no se hace en el servidor de hosting**: tarda minutos y usa
varios GB de memoria, lo que ralentizaría las demás webs. Se hace en GitHub:

1. Haces `git push` a `main`.
2. GitHub Actions compila el binario y el frontend.
3. El resultado se publica en una rama aparte, `deploy`.
4. GitHub avisa al panel, que descarga esa rama, cambia a la versión nueva y
   reinicia la aplicación. El corte es de menos de un segundo.

Cada despliegue queda guardado como una versión. Si algo sale mal, se vuelve a
la anterior con un clic.

## Antes de empezar

- Un dominio en el panel con SSL.
- Que tu plan incluya aplicaciones (si no ves la pestaña **Aplicación**, pídeselo
  al administrador).
- Tu proyecto en un repositorio de GitHub.

## Paso 1. Añade el flujo de compilación a tu repositorio

Copia [`desplegar-rust.yml`](desplegar-rust.yml) a tu proyecto como
`.github/workflows/desplegar.yml` y ajusta las variables del principio:

| Variable | Qué poner |
|---|---|
| `BINARIO` | El `name` de `[package]` en tu `Cargo.toml` |
| `RAMA_DESPLIEGUE` | Déjala en `deploy` |
| `ARCHIVOS` | Carpetas que la app necesita además del binario. Para Laravel Rust: `public resources lang database` |

Haz `git push`. La primera compilación tarda unos 10 minutos; las siguientes,
bastante menos. Al terminar existirá la rama `deploy` en tu repositorio. El
último paso («Avisar al panel») avisará de que falta un secreto: es normal, se
configura en el paso 4.

> No cambies `runs-on: ubuntu-24.04` por `ubuntu-latest`. Un binario compilado
> en un sistema más nuevo que el del servidor no arranca.

## Paso 2. Crea el dominio como Aplicación

En **Dominios → Crear dominio**, elige el tipo **Aplicación**. Si el dominio ya
existe, se convierte desde su pestaña **Aplicación** (paso 5).

## Paso 3. Conecta el repositorio

En la pestaña **Git** del dominio:

| Campo | Valor |
|---|---|
| URL del repositorio | La de tu repositorio |
| Rama | `deploy` |
| Comandos de build | Vacío (ya viene compilado) |
| Carpetas persistentes | Las que guardan datos de producción, una por línea |

**Carpetas persistentes** es el punto que no hay que saltarse. Cada despliegue
es una carpeta nueva con lo que hay en el repositorio; todo lo que la aplicación
escribe mientras funciona se perdería en el siguiente despliegue si no está en
esta lista. Para Laravel Rust:

```
storage
```

Añade también las carpetas donde se guarden subidas de usuarios (por ejemplo
`public/uploads`). Si usas SQLite, la base está dentro de `storage`, así que ya
queda cubierta. El archivo `.env` se conserva solo.

Si el repositorio es privado, pulsa **Generar clave** y añade esa clave en
GitHub: *Settings → Deploy keys → Add deploy key* (solo lectura).

Pulsa **Activar y desplegar**. La carpeta web del dominio tiene que estar vacía.

## Paso 4. Activa el despliegue automático

1. En la pestaña **Git** del dominio, copia la URL de **Auto-deploy por Webhook**.
2. En GitHub: *Settings → Secrets and variables → Actions → New repository secret*.
   - Nombre: `SVQ_WEBHOOK_URL`
   - Valor: la URL copiada

No hace falta añadir un webhook en *Settings → Webhooks*: el flujo avisa al
panel él mismo, cuando la versión ya está publicada.

## Paso 5. Configura la aplicación

En la pestaña **Aplicación** del dominio. Para Laravel Rust puedes pulsar el
preajuste **Laravel Rust** y cambiar el nombre del binario:

| Campo | Valor |
|---|---|
| Carpeta de la aplicación | `public_html` |
| Carpeta de estáticos | `public` |
| Comando de arranque | `./mi-app serve --host 127.0.0.1 --port {port}` |

`{port}` lo sustituye el panel por el puerto que asigna a tu aplicación. El
programa debe escuchar en `127.0.0.1` y en ese puerto.

**Procesos extra**, si tu aplicación los usa:

| Nombre | Tipo | Comando |
|---|---|---|
| `cola` | Permanente | `./mi-app queue:work --max-time 3600` |
| `tareas` | Tarea programada, cada minuto | `./mi-app schedule:run` |

## Paso 6. Crea el archivo .env

En la pestaña **Aplicación → Archivo .env**, pega la configuración de
producción y pulsa **Guardar y reiniciar**. Lo mínimo para Laravel Rust:

```
APP_ENV=production
APP_DEBUG=false
APP_URL=https://tu-dominio.com
APP_KEY=...
```

La base de datos, según la que uses:

- **SQLite**: `DATABASE_URL=sqlite://storage/app/base.sqlite?mode=rwc`
- **PostgreSQL**: créala en *Bases de datos → PostgreSQL* y copia la
  `DATABASE_URL` que muestra el panel al crearla.
- **MariaDB**: créala en *Bases de datos* y usa `127.0.0.1`, puerto `3306`.

## Día a día

- **Publicar cambios:** `git push`. Sigue el progreso en la pestaña *Actions* de
  GitHub y el resultado en la pestaña **Git** del dominio.
- **Volver atrás:** pestaña **Git**, botón **Rollback** sobre una versión
  anterior. La aplicación se reinicia sola.
- **Ver errores:** pestaña **Aplicación → Salida**.
- **Migraciones de base de datos:** el panel no las lanza solo. Ejecútalas tras
  desplegar, o haz que tu aplicación las aplique al arrancar.

## Problemas frecuentes

| Síntoma | Causa habitual |
|---|---|
| Error 502 en la web | La aplicación no arranca. Mira **Aplicación → Salida** |
| `GLIBC_2.xx not found` en la salida | El binario se compiló en un sistema más nuevo que el servidor. Usa `runs-on: ubuntu-24.04` |
| «Permission denied» al arrancar | El binario no es ejecutable. El flujo de esta guía lo publica ya con permiso de ejecución |
| Los datos desaparecen tras desplegar | Falta esa carpeta en **Carpetas persistentes** |
| Las imágenes o el CSS no cargan | La **Carpeta de estáticos** no es la correcta, o `ARCHIVOS` no incluye `public` |
| El despliegue no se dispara | Falta el secreto `SVQ_WEBHOOK_URL` o la rama del panel no es `deploy` |

## Otros lenguajes

El mismo esquema vale para Go, y para Node.js cambiando la compilación: lo que
importa es que la rama `deploy` contenga la aplicación lista para ejecutar y que
el comando de arranque escuche en `127.0.0.1` y en `{port}`.
