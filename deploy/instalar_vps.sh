#!/usr/bin/env bash
# Instala o Álbum de Fotos no subdomínio album.m3d.pro, rodando numa porta própria (> 1024)
# que não é usada por nenhum outro serviço da VPS. O Nginx/Apache recebe o subdomínio
# (portas 80/443 com HTTPS) e repassa para essa porta.
#
# Uso (como root, dentro da pasta do repositório):
#   sudo bash deploy/instalar_vps.sh [opções]
#
# Opções:
#   --porta N        usa a porta N (1025–65535). Sem isso, escolhe a primeira livre a partir de 8765
#                    (ou mantém a porta de uma instalação anterior).
#   --pasta CAMINHO  pasta das fotos (sem isso, procura a pasta Fotos do medph7.m3d.pro)
#   --dominio NOME   padrão: album.m3d.pro
#   --email EMAIL    e-mail para o certificado HTTPS (opcional)
#   --expor-porta    também libera acesso direto em http://album.m3d.pro:PORTA (sem HTTPS)
#
# Antes: no DNS de m3d.pro crie um registro A   album  ->  159.223.22.82
set -euo pipefail

PORTA=""; MIDIA=""; DOMINIO="album.m3d.pro"; EMAIL=""; EXPOR=0
while [ $# -gt 0 ]; do
  case "$1" in
    --porta) PORTA="$2"; shift 2;;
    --pasta) MIDIA="$2"; shift 2;;
    --dominio) DOMINIO="$2"; shift 2;;
    --email) EMAIL="$2"; shift 2;;
    --expor-porta) EXPOR=1; shift;;
    -h|--help) sed -n '2,20p' "$0"; exit 0;;
    *) if [ -z "$MIDIA" ] && [ -d "$1" ]; then MIDIA="$1"; shift; else echo "Opção desconhecida: $1"; exit 1; fi;;
  esac
done

APP_DIR=/opt/album
DADOS=/var/lib/album
ENV_FILE=/etc/album.env
ORIGEM="$(cd "$(dirname "$0")/.." && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "Rode como root (sudo)."; exit 1; }
[ -f "$ORIGEM/album.py" ] || { echo "album.py não encontrado em $ORIGEM"; exit 1; }
command -v ss >/dev/null || apt-get install -y iproute2 >/dev/null

# ---------- funções de porta
porta_escutando() {   # há algum processo escutando nesta porta (TCP, qualquer endereço)?
  ss -ltnH 2>/dev/null | awk '{print $4}' | grep -qE "[:.]$1\$"
}
porta_em_config() {   # a porta aparece em configurações de outros serviços web/containers?
  grep -rqsE --exclude=album --exclude=album.conf "(:|\s)$1([^0-9]|\$)" \
    /etc/nginx/sites-enabled /etc/nginx/conf.d /etc/apache2/sites-enabled /etc/apache2/ports.conf 2>/dev/null && return 0
  command -v docker >/dev/null && docker ps --format '{{.Ports}}' 2>/dev/null | grep -qE "[:.]$1->" && return 0
  return 1
}
porta_do_album() {    # a porta está sendo usada pelo próprio serviço album?
  systemctl is-active --quiet album 2>/dev/null && ss -ltnpH 2>/dev/null | grep -E "[:.]$1\s" | grep -q python
}
porta_livre() { ! porta_escutando "$1" && ! porta_em_config "$1"; }

# ---------- 1. escolher a porta
ANTERIOR=""
[ -f "$ENV_FILE" ] && ANTERIOR=$(sed -n 's/^PORTA=//p' "$ENV_FILE")
if [ -n "$PORTA" ]; then
  [[ "$PORTA" =~ ^[0-9]+$ ]] && [ "$PORTA" -gt 1024 ] && [ "$PORTA" -le 65535 ] || { echo "Porta inválida: $PORTA (use 1025–65535)"; exit 1; }
  if ! porta_livre "$PORTA" && ! porta_do_album "$PORTA"; then
    echo "!! A porta $PORTA já está em uso:"; ss -ltnpH 2>/dev/null | grep -E "[:.]$PORTA\s" || true
    echo "   Escolha outra com --porta, ou rode sem --porta para escolher uma livre automaticamente."; exit 1
  fi
elif [ -n "$ANTERIOR" ] && { porta_livre "$ANTERIOR" || porta_do_album "$ANTERIOR"; }; then
  PORTA="$ANTERIOR"; echo "==> Mantendo a porta da instalação anterior: $PORTA"
else
  P=8765
  while [ "$P" -le 65000 ] && ! porta_livre "$P"; do P=$((P+1)); done
  [ "$P" -le 65000 ] || { echo "Nenhuma porta livre encontrada."; exit 1; }
  PORTA="$P"
fi
echo "==> Porta do álbum: $PORTA"

# ---------- 2. pasta das fotos (do medph7)
if [ -z "$MIDIA" ] && [ -f "$ENV_FILE" ]; then MIDIA=$(sed -n 's/^MIDIA=//p' "$ENV_FILE" | tr -d '"'); fi
if [ -z "$MIDIA" ]; then
  echo "==> Procurando a pasta de fotos do medph7.m3d.pro..."
  CONFS=$(grep -rliE 'medph7' /etc/nginx /etc/apache2 /etc/httpd 2>/dev/null || true)
  RAIZES=""
  [ -n "$CONFS" ] && RAIZES=$(grep -hoiE '^\s*(root|DocumentRoot)\s+\S+' $CONFS 2>/dev/null | awk '{print $2}' | tr -d '";' | sort -u || true)
  for R in $RAIZES /var/www/medph7* /var/www/html /home/*/medph7*; do
    [ -d "$R" ] || continue
    C=$(find "$R" -maxdepth 4 -type d -iname 'fotos' 2>/dev/null | head -1)
    if [ -n "$C" ]; then MIDIA="$C"; break; fi
  done
  if [ -n "$MIDIA" ]; then read -rp "Encontrei: $MIDIA  — usar esta pasta? [S/n] " R; [[ "$R" =~ ^[Nn] ]] && MIDIA=""; fi
  [ -n "$MIDIA" ] || read -rp "Caminho completo da pasta das fotos: " MIDIA
fi
[ -d "$MIDIA" ] || { echo "Pasta não existe: $MIDIA"; exit 1; }
MIDIA="$(cd "$MIDIA" && pwd)"
echo "==> Pasta de mídia: $MIDIA ($(find "$MIDIA" -type f | wc -l) arquivos)"

# ---------- 3. servidor web existente
if systemctl is-active --quiet nginx 2>/dev/null; then WEB=nginx
elif systemctl is-active --quiet apache2 2>/dev/null; then WEB=apache
elif porta_escutando 80; then WEB=manual
else WEB=nginx; fi
echo "==> Servidor web: $WEB"

# ---------- 4. pacotes
apt-get update -y
PKGS="python3 python3-pil ffmpeg acl certbot curl"
case "$WEB" in nginx) PKGS="$PKGS nginx python3-certbot-nginx";; apache) PKGS="$PKGS python3-certbot-apache";; esac
DEBIAN_FRONTEND=noninteractive apt-get install -y $PKGS
python3 -m pip install --break-system-packages pillow-heif >/dev/null 2>&1 || true

# ---------- 5. usuário, app, permissões (somente leitura nas fotos)
id album >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin album
mkdir -p "$APP_DIR" "$DADOS"
install -m 644 "$ORIGEM/album.py" "$APP_DIR/album.py"
chown -R album:album "$APP_DIR" "$DADOS"
if getent group albuns >/dev/null && [ "$(stat -c %G "$MIDIA")" = albuns ]; then
  # pasta comum criada por deploy/criar_pasta_albuns.sh: o álbum pode ler e organizar
  usermod -aG albuns album
  setfacl -R -m u:album:rwX "$MIDIA" 2>/dev/null || true; setfacl -R -d -m u:album:rwX "$MIDIA" 2>/dev/null || true
else
  setfacl -R -m u:album:rX "$MIDIA"; setfacl -R -d -m u:album:rX "$MIDIA"
fi
P="$MIDIA"; while [ "$P" != "/" ]; do P="$(dirname "$P")"; setfacl -m u:album:x "$P" 2>/dev/null || true; done
sudo -u album test -r "$MIDIA" || { echo "!! O usuário album não consegue ler $MIDIA"; exit 1; }

# ---------- 6. configuração persistente + serviço
HOST=127.0.0.1; [ "$EXPOR" = 1 ] && HOST=0.0.0.0
cat > "$ENV_FILE" <<EOF
# Configuração do Álbum de Fotos (altere e rode: systemctl restart album)
PORTA=$PORTA
HOST=$HOST
MIDIA="$MIDIA"
DOMINIO=$DOMINIO
EOF
cat > /etc/systemd/system/album.service <<'EOF'
[Unit]
Description=Album de Fotos
After=network.target

[Service]
User=album
Group=album
EnvironmentFile=/etc/album.env
WorkingDirectory=/opt/album
ExecStart=/usr/bin/python3 /opt/album/album.py --host ${HOST} --port ${PORTA} --porta-fixa --data /var/lib/album --dir ${MIDIA} --no-browser
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable album >/dev/null
systemctl restart album
for i in 1 2 3 4 5 6; do curl -fsS "http://127.0.0.1:$PORTA/api/state" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "http://127.0.0.1:$PORTA/api/state" >/dev/null || { echo "!! O app não respondeu na porta $PORTA:"; journalctl -u album -n 30 --no-pager; exit 1; }
echo "==> App respondendo em 127.0.0.1:$PORTA"

# ---------- 7. subdomínio -> porta (proxy reverso)
if [ "$WEB" = nginx ]; then
cat > /etc/nginx/sites-available/album <<EOF
# $DOMINIO -> Álbum de Fotos (porta $PORTA)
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
# $DOMINIO -> Álbum de Fotos (porta $PORTA)
<VirtualHost *:80>
    ServerName $DOMINIO
    ProxyPreserveHost On
    ProxyPass / http://127.0.0.1:$PORTA/ flushpackets=on
    ProxyPassReverse / http://127.0.0.1:$PORTA/
    ProxyTimeout 600
</VirtualHost>
EOF
  a2ensite album >/dev/null && apache2ctl configtest && systemctl reload apache2
  CERT="--apache"
else
  CERT=""
  echo "!! A porta 80 é usada por outro programa. Aponte $DOMINIO para http://127.0.0.1:$PORTA nele."
fi

# ---------- 8. HTTPS e firewall
if [ -n "$CERT" ]; then
  if [ -n "$EMAIL" ]; then M="-m $EMAIL"; else M="--register-unsafely-without-email"; fi
  certbot $CERT -d "$DOMINIO" --non-interactive --agree-tos $M --redirect \
    || echo "!! HTTPS falhou. Confira se o DNS de $DOMINIO aponta para esta VPS e rode: certbot $CERT -d $DOMINIO"
fi
if command -v ufw >/dev/null && ufw status | grep -q active; then
  ufw allow 'Nginx Full' >/dev/null 2>&1 || ufw allow 'Apache Full' >/dev/null 2>&1 || true
  if [ "$EXPOR" = 1 ]; then ufw allow "$PORTA/tcp" >/dev/null; else ufw deny "$PORTA/tcp" >/dev/null 2>&1 || true; fi
fi

echo
echo "Pronto!"
echo "  https://$DOMINIO   ->  porta interna $PORTA"
[ "$EXPOR" = 1 ] && echo "  Acesso direto:  http://$DOMINIO:$PORTA  (sem HTTPS)"
echo "  Fotos (somente leitura): $MIDIA"
echo "  Configuração: $ENV_FILE  |  Logs: journalctl -u album -f  |  Reiniciar: systemctl restart album"
