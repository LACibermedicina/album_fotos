#!/usr/bin/env bash
# Instala o Álbum de Fotos em album.m3d.pro, lendo as fotos de uma pasta já existente na VPS
# (por exemplo, a pasta Fotos do medph7.m3d.pro). Funciona com Nginx ou Apache já instalados.
#
# Uso (como root, dentro da pasta "album" descompactada):
#     sudo bash deploy/instalar_vps.sh                      # tenta achar a pasta Fotos do medph7
#     sudo bash deploy/instalar_vps.sh /caminho/das/Fotos   # informa a pasta
#     sudo bash deploy/instalar_vps.sh /caminho album.m3d.pro seu@email.com
#
# Antes: no DNS de m3d.pro crie um registro A   album  ->  159.223.22.82
set -euo pipefail

MIDIA="${1:-}"
DOMINIO="${2:-album.m3d.pro}"
EMAIL="${3:-}"
PORTA=8765
APP_DIR=/opt/album
DADOS=/var/lib/album
ORIGEM="$(cd "$(dirname "$0")/.." && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "Rode como root (sudo)."; exit 1; }
[ -f "$ORIGEM/album.py" ] || { echo "album.py não encontrado em $ORIGEM"; exit 1; }

# ---------- 1. localizar a pasta das fotos do medph7
if [ -z "$MIDIA" ]; then
    echo "==> Procurando a pasta de fotos do medph7.m3d.pro..."
    CONFS=$(grep -rliE 'medph7' /etc/nginx /etc/apache2 /etc/httpd 2>/dev/null || true)
    RAIZES=""
    [ -n "$CONFS" ] && RAIZES=$(grep -hoiE '^\s*(root|DocumentRoot)\s+\S+' $CONFS 2>/dev/null | awk '{print $2}' | tr -d '";' | sort -u || true)
    for R in $RAIZES /var/www/medph7* /var/www/html /home/*/medph7* ; do
        [ -d "$R" ] || continue
        C=$(find "$R" -maxdepth 4 -type d -iname 'fotos' 2>/dev/null | head -1)
        if [ -n "$C" ]; then MIDIA="$C"; break; fi
    done
    if [ -n "$MIDIA" ]; then
        read -rp "Encontrei: $MIDIA  — usar esta pasta? [S/n] " R
        [[ "$R" =~ ^[Nn] ]] && MIDIA=""
    fi
    if [ -z "$MIDIA" ]; then
        read -rp "Caminho completo da pasta das fotos: " MIDIA
    fi
fi
[ -d "$MIDIA" ] || { echo "Pasta não existe: $MIDIA"; exit 1; }
MIDIA="$(cd "$MIDIA" && pwd)"
echo "    Pasta de mídia: $MIDIA  ($(find "$MIDIA" -type f | wc -l) arquivos)"

# ---------- 2. servidor web existente
WEB=""
if systemctl is-active --quiet nginx 2>/dev/null; then WEB=nginx
elif systemctl is-active --quiet apache2 2>/dev/null; then WEB=apache
elif systemctl is-active --quiet httpd 2>/dev/null; then WEB=httpd
elif ss -ltn 2>/dev/null | grep -qE ':80\s'; then
    echo "!! A porta 80 está em uso por outro programa (não Nginx/Apache). Configure o proxy manualmente para http://127.0.0.1:$PORTA"; WEB=manual
else WEB=nginx; fi
echo "==> Servidor web: $WEB"

# ---------- 3. pacotes
echo "==> Instalando dependências"
apt-get update -y
PKGS="python3 python3-pil ffmpeg acl certbot"
case "$WEB" in
  nginx)  PKGS="$PKGS nginx python3-certbot-nginx";;
  apache) PKGS="$PKGS python3-certbot-apache";;
esac
DEBIAN_FRONTEND=noninteractive apt-get install -y $PKGS
python3 -m pip install --break-system-packages pillow-heif >/dev/null 2>&1 || true

# ---------- 4. usuário, app e permissões (somente leitura nas fotos do medph7)
id album >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin album
mkdir -p "$APP_DIR" "$DADOS"
install -m 644 "$ORIGEM/album.py" "$APP_DIR/album.py"
chown -R album:album "$APP_DIR" "$DADOS"
setfacl -R -m u:album:rX "$MIDIA"
setfacl -R -d -m u:album:rX "$MIDIA"
P="$MIDIA"; while [ "$P" != "/" ]; do P="$(dirname "$P")"; setfacl -m u:album:x "$P" 2>/dev/null || true; done
sudo -u album test -r "$MIDIA" || { echo "!! O usuário album não consegue ler $MIDIA"; exit 1; }

# ---------- 5. serviço
cat > /etc/systemd/system/album.service <<EOF
[Unit]
Description=Album de Fotos ($DOMINIO)
After=network.target

[Service]
User=album
Group=album
WorkingDirectory=$APP_DIR
ExecStart=/usr/bin/python3 $APP_DIR/album.py --host 127.0.0.1 --port $PORTA --data $DADOS --dir "$MIDIA" --no-browser
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable album >/dev/null
systemctl restart album
sleep 2
curl -fsS "http://127.0.0.1:$PORTA/api/state" >/dev/null && echo "==> App rodando na porta $PORTA" || { journalctl -u album -n 30 --no-pager; exit 1; }

# ---------- 6. proxy reverso
if [ "$WEB" = nginx ]; then
cat > /etc/nginx/sites-available/album <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $DOMINIO;
    client_max_body_size 2g;
    location / {
        proxy_pass http://127.0.0.1:$PORTA;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_read_timeout 600s;
    }
}
EOF
    ln -sf /etc/nginx/sites-available/album /etc/nginx/sites-enabled/album
    nginx -t && systemctl reload nginx
    CERT="--nginx"
elif [ "$WEB" = apache ]; then
    a2enmod proxy proxy_http headers >/dev/null
cat > /etc/apache2/sites-available/album.conf <<EOF
<VirtualHost *:80>
    ServerName $DOMINIO
    ProxyPreserveHost On
    ProxyPass / http://127.0.0.1:$PORTA/ flushpackets=on
    ProxyPassReverse / http://127.0.0.1:$PORTA/
    RequestHeader set X-Forwarded-Proto "http"
    ProxyTimeout 600
</VirtualHost>
EOF
    a2ensite album >/dev/null && apache2ctl configtest && systemctl reload apache2
    CERT="--apache"
else
    CERT=""
fi

# ---------- 7. HTTPS
if [ -n "$CERT" ]; then
    echo "==> Certificado HTTPS"
    if [ -n "$EMAIL" ]; then M="-m $EMAIL"; else M="--register-unsafely-without-email"; fi
    certbot $CERT -d "$DOMINIO" --non-interactive --agree-tos $M --redirect \
      || echo "!! HTTPS falhou. Confira se o DNS de $DOMINIO já aponta para esta VPS e rode: certbot $CERT -d $DOMINIO"
fi

echo
echo "Pronto!  Abra https://$DOMINIO e crie o administrador na primeira tela."
echo "Fotos lidas de: $MIDIA (somente leitura — o medph7 continua funcionando igual)"
echo "Logs: journalctl -u album -f   |   Reiniciar: systemctl restart album"
