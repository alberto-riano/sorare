# Despliegue en una EC2 Ubuntu

El repositorio incluye dos scripts:

- `setup.sh`: prepara una EC2 por primera vez (Python, Node, Gunicorn, systemd y nginx).
- `deploy.sh`: aplica las siguientes versiones con comprobaciones y health check.

## Primera instalación

En una EC2 Ubuntu con los puertos 22 y 80 abiertos (también 443 si tendrá HTTPS):

```bash
git clone URL_DEL_REPOSITORIO sorare
cd sorare
bash setup.sh
```

El instalador pregunta el dominio/IP y la subruta. Por defecto publica el panel
en `http://DOMINIO/sorare/`. Si la EC2 ya tiene un `server` de nginx para ese
dominio, no habilites dos bloques con el mismo `server_name`: copia los tres
`location` generados en `/etc/nginx/sites-available/sorare` al bloque existente
y deshabilita el nuevo con:

```bash
sudo unlink /etc/nginx/sites-enabled/sorare
sudo nginx -t && sudo systemctl reload nginx
```

La credencial de Sorare no viaja en Git. Desde el equipo local:

```bash
scp config/config.txt ubuntu@IP_EC2:/ruta/al/repo/config/config.txt
ssh ubuntu@IP_EC2 'chmod 600 /ruta/al/repo/config/config.txt'
```

Los pagos ETH actuales se firman en Base y necesitan la clave Ethereum del
wallet Sorare, distinta de la clave StarkEx histórica. Expórtala desde tu wallet
en Sorare y añádela directamente en `config/config.txt` (nunca en Git):

```text
ETHEREUM_PRIVATE_KEY=0x...
```

No sustituyas `PRIVATE_KEY`: se sigue utilizando para autorizaciones StarkEx.

Si se usa un dominio, activa TLS al terminar:

```bash
sudo apt-get install certbot python3-certbot-nginx
sudo certbot --nginx -d sorare.example.com
nano deploy/.env  # DJANGO_SECURE_COOKIES=true
./deploy.sh
```

No publiques este panel sin HTTPS: permite pujar y vender activos reales.

## Despliegues posteriores

Después de subir cambios al repositorio, en la EC2:

```bash
cd /ruta/al/repo
./deploy.sh
```

El script hace `git pull --ff-only`, instala dependencias Python y Node,
comprueba Django y migraciones pendientes, migra, recopila estáticos, reinicia
Gunicorn, mantiene activos los workers de pujas y ventas y comprueba `/healthz/`
directamente sobre el socket. Si encuentra
cambios locales inesperados, se detiene antes del pull.

## Datos que deben persistir

- `deploy/.env`: configuración Django, no versionada.
- `config/config.txt`: email, JWT y claves Sorare, no versionado.
- `web/db.sqlite3`: usuarios y sesiones del panel, no versionado.
- `output/`: Excel y logs generados, no versionado.

Haz copias de esos datos, especialmente `config/config.txt` y `web/db.sqlite3`.
Para automatizaciones, adapta `deploy/crontab.example` a la ruta real del repo.

La pestaña Oportunidades se recalcula en segundo plano cada dos horas. Si has
creado una API key en los ajustes de desarrollador de Sorare, puedes añadirla
como `APIKEY=...` a `config/config.txt`; es opcional, pero aumenta los límites
de consulta del análisis de mercado.

El detector de nuevas ventas consulta cada 30 minutos únicamente los anuncios
creados o modificados desde la comprobación anterior. Su estado para evitar
avisos duplicados se conserva en `output/market_listing_alert_state.json`.

Los movimientos de `burguis` y `blasco93` se actualizan automáticamente cada
4 horas (00, 04, 08, 12, 16 y 20 h, `Europe/Madrid`). La actualización normal
relee solamente los dos últimos días y fusiona por id; un barrido completo queda
reservado para cuando se amplía manualmente la fecha inicial del historial. Los
niveles del modo Pro y de Hot Streaks ya capturados se conservan siempre, también
en un barrido completo, porque Sorare los borra de sus tableros al reiniciarse.

El inventario usado por **Vender** y **Retirar ventas** se reconstruye para las
tres rarezas cada madrugada a las 04:00 (`Europe/Madrid`). La pantalla de
retirada permite lanzar esa misma actualización en cualquier momento.

Comandos útiles:

```bash
sudo systemctl status sorare-web
sudo systemctl status sorare-sales-worker
sudo systemctl status sorare-market-listing-alert.timer
sudo systemctl status sorare-token-alert.timer
sudo systemctl status sorare-daily-movement-sync.timer
sudo systemctl status sorare-nightly-sales-refresh.timer
sudo journalctl -u sorare-web -n 100 --no-pager
sudo journalctl -u sorare-sales-worker -n 100 --no-pager
sudo journalctl -u sorare-market-listing-alert.service -n 100 --no-pager
sudo journalctl -u sorare-daily-movement-sync.service -n 100 --no-pager
sudo journalctl -u sorare-nightly-sales-refresh.service -n 100 --no-pager
sudo nginx -t
```
