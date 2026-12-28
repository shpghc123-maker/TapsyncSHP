# Pendientes de la 7.0: diseño y plan

**Para qué:** que TapsyncSHP se pueda dejar andando todos los días sin pensar en ella (arranca
sola, no se pisa consigo misma, se detiene y se atenúa fácil) y que moleste menos mientras se juega.
Todo entra en la 7.0, que todavía es un borrador sin publicar.

**Fuera de alcance:** hacer más rápida la L930 (~0,4 s por cambio es su límite), un selector de
idioma, y crear el inicio con Windows en la versión portable.

## Decisiones

| Tema | Decisión | Alternativa descartada |
|---|---|---|
| Una sola instancia | Mutex de Windows (se libera aunque la app se caiga) + `QLocalServer` para pedirle a la primera que muestre su ventana. Si la primera se está cerrando, la segunda espera | Archivo de bloqueo: queda huérfano tras un corte. Solo `QLocalServer`: en Windows dos procesos pueden escuchar el mismo nombre |
| Inicio con Windows | El acceso directo del instalador pasa `--startup`: bandeja, sin ventana, sincroniza lo guardado. Si ninguna luz responde sigue probando sin error y sin capturar la pantalla. Si faltan credenciales o luces, abre la ventana | Subir los 20 s: el Wi-Fi puede tardar más, y con las luces desenchufadas el error saltaría igual |
| Detener | Botón en la ventana, activo solo mientras sincroniza | |
| Brillo máximo | 10-100 %, 100 = como siempre. Escala en vez de recortar. Todos los modos. Si el mínimo es mayor, manda el máximo. Los umbrales de envío se deciden antes de escalar, para que de noche responda igual | Recortar en el tope: aplana las partes brillantes |
| Al detener | "Apagar las luces" (como siempre) o "Dejarlas como estaban": se lee el estado antes de encenderlas y se restaura color, blanco, brillo, efecto o apagada | |
| Blancos | Solo L530/L535/L630 y modos de pantalla. Casi gris (saturación < 12, y vuelve a color al pasar 18) -> temperatura de color calculada del tinte, 2500-6500 K. Casilla para desactivarlo | Todas las luces: la L920 no tiene blancos regulables |
| Diagnóstico | Señal y sobrecalentamiento por luz, leídos al conectar y cada 60 s cuando la luz está libre. Línea bajo el estado; aviso (sin ventana) si se sobrecalienta | Una consulta en paralelo: competiría con los colores |
| Idioma | Todo en español, incluidos los mensajes. El registro (`tapsyncshp.log`) y `[stats]` siguen en inglés | Dos idiomas con selector: mucho texto más para mantener |
| GPU | Mipmaps de Direct3D 11: se copia a RAM una miniatura (~480-640 px de ancho). La grilla de colores queda igual (celdas de ~16 px). Al abrir se compara con la copia completa; si no coincide o falla, se usa el camino de siempre | Compute shader: más control, pero hay que compilar y distribuir shaders |

## Límites conocidos
- Un efecto propio creado en la app Tapo solo se restaura si la luz informa el efecto completo;
  si no, vuelve con su color principal.
- Si la app se cierra a la fuerza, el estado previo se pierde: al detener la próxima vez, se apaga.

## Plan (cada tarea: prueba que falla, código, prueba que pasa, commit)

1. **`instance.py` + `gui.main()`**: `SingleInstance(name)`, `acquire(timeout_s) -> bool`,
   `ask_running(show) -> "ok" | "quitting" | None`, señal `show_requested`, `set_quitting()`.
   Prueba con procesos reales en `tools/test_daily.py`.
2. **`--startup`**: `AmbilightController.start(config, monitor, patient=False)`, `installer.iss`.
3. **Detener + brillo máximo**: `color.lift_floor(v, floor, ceiling=100)`, `tuning.max_brightness`.
4. **`lights.py`**: `LightState`, `read_info(dev)`, `restore(dev, state)`; clave `on_stop`.
5. **Blancos**: `lights.white_kelvin(h, s)`, `lights.WhiteSwitch`; `tuning.natural_whites`.
6. **Diagnóstico**: `lights.Health`, señal `health_message(str, bool)`.
7. **Español**: `gui.py`, `zones.py`, `letterbox.describe`, mensajes de `engine.py`; prueba que
   busca palabras inglesas en la ventana.
8. **`gpu.py`**: `MipShrinker(device, context, w, h, fmt)`, `shrink(texture) -> ndarray`;
   prueba con un dispositivo WARP (sin pantalla) y `--live` con el escritorio real, con tiempos.
9. **README, prueba completa, instalador.**

## Casos que más pueden molestar (cada uno con su prueba)
- Abrir la app mientras la anterior todavía está apagando la tira.
- Encender la PC con las luces desenchufadas: ni error ni CPU gastada; se suman al enchufarlas.
- Detener con "dejarlas como estaban" cuando la luz no pudo informar su estado: se apaga.
- Un gris que oscila en el límite no debe hacer parpadear la lámpara entre blanco y color.
- Una placa de video que no puede hacer la miniatura: se sigue como hoy.
