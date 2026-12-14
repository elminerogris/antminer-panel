# Auto-Pull antes de trabajar

Siempre que el usuario dé una orden o tarea que involucre leer o modificar código, **antes de hacer cualquier otra cosa**, ejecutá `git pull origin main` en ambos repos:

1. `cd c:\Users\giova\ElMineroGris\antminer-panel; git pull origin main`
2. `cd c:\Users\giova\ElMineroGris\el-minero-gris-android; git pull origin main`

No preguntes al usuario — hacelo automáticamente y en silencio. Si el pull falla (ej. conflicto, error de red), informá al usuario del error antes de continuar.

Esto garantiza que siempre se trabaja con el código más reciente de GitHub, incluso si el usuario editó archivos directamente desde la web de GitHub.
