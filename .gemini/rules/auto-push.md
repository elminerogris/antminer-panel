# Auto-Push después de editar archivos

Siempre que termines de editar, crear o modificar archivos en este workspace (`antminer-panel/`), **automáticamente** haz lo siguiente como último paso antes de responder al usuario:

1. `git add` de todos los archivos nuevos o modificados en `antminer-panel/`
2. `git commit -m "<mensaje descriptivo del cambio>"` con un mensaje en español que resuma lo hecho
3. `git push origin main`

No preguntes al usuario si quiere hacer push — hazlo siempre. Si el push falla (ej. conflicto, auth error), informa al usuario del error.

Esto aplica al repo en `c:\Users\giova\ElMineroGris\antminer-panel\`.
