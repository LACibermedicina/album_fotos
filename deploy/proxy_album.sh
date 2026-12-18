#!/usr/bin/env bash
# Proxy reverso: faz album.m3d.pro abrir a instalação do Álbum, que roda numa porta
# própria (> 1000, livre). Detecta Nginx, Apache ou Caddy; configura HTTPS e testa tudo.
#
# Uso (como root, depois de instalar o álbum com deploy/instalar_vps.sh):
#   sudo bash deploy/proxy_album.sh                    # usa/valida a porta atual do álbum
#   sudo bash deploy/proxy_album.sh --porta 8790       # muda o álbum para a porta 8790
#   sudo bash deploy/proxy_album.sh --dominio album.m3d.pro --email voce@exemplo.com
#   sudo bash deploy/proxy_album.sh --sem-https        # só HTTP (ex.: DNS ainda propagando)
set -euo pipefail

DOMINIO=""; PORTA=""; EMAIL=""; HTTPS=1
while [ $# -gt 0 ]; do
  case "$1" in
    --porta) PORTA="$2"; shift 2;;
    --dominio) DOMINIO="$2"; shift 2;;
    --email) EMAIL="$2"; shift 2;;
    --sem-https) HTTPS=0; shift;;
    -h|--help) sed -n '2,11p' "$0"; exit 0;;
    *) echo "Opção desconhecida: $1"; exit 1;;
  esac
done

ENV_FILE=/etc/album.env
[ "$(id -u)" -eq 0 ] || { echo "Rode como root (sudo)."; exit 1; }
[ -f "$ENV_FILE" ] && [ -f /etc/systemd/system/album.service ] || {
  echo "O álbum ainda não está instalado. Rode primeiro: sudo bash deploy/instalar_vps.sh"; exit 1; }
command -v ss >/dev/null || apt-get install -y iproute2 >/dev/null
command -v curl >/dev/null || apt-get install -y curl >/dev/null

ATUAL=$(sed -n 's/^PORTA=//p' "$ENV_FILE")
[ -n "$DOMINIO" ] || DOMINIO=$(sed -n 's/^DOMINIO=//p' "$ENV_FILE")
[ -n "$DOMINIO" ] || DOMINIO=album.m3d.pro
ok()   { echo "  ✓ $*"; }
falha(){ echo "  ✗ $*"; }

# ---------- 1. porta (> 1000, não usada por outros serviços)
escutando() { ss -ltnH 2>/dev/null | awk '{print $4}' | grep -qE "[:.]$1\$"; }
do_album()  {   # a porta é do processo do serviço "album" (não de outro programa qualquer)?
  local pid; pid=$(systemctl show -p MainPID --value album 2>/dev/null || true)
  [ -n "$pid" ] && [ "$pid" != 0 ] && ss -ltnpH 2>/dev/null | grep -E "[:.]$1\s" | grep -q "pid=$pid,"
}
em_config() {
  grep -rqsE --exclude=album --exclude=album.conf --exclude=album.caddy "(:|\s)$1([^0-9]|\$)" \
    /etc/nginx/sites-enabled /etc/nginx/conf.d /etc/apache2/sites-enabled /etc/apache2/ports.conf /etc/caddy 2>/dev/null && return 0
  command -v docker >/dev/null && docker ps --format '{{.Ports}}' 2>/dev/null | grep -qE "[:.]$1->" && return 0
  return 1
}
livre() { ! escutando "$1" && ! em_config "$1"; }

echo "==> Porta"
if [ -n "$PORTA" ]; then
  [[ "$PORTA" =~ ^[0-9]+$ ]] && [ "$PORTA" -gt 1024 ] && [ "$PORTA" -le 65535 ] || { echo "Porta inválida: $PORTA (use 1025–65535)"; exit 1; }
  if [ "$PORTA" != "$ATUAL" ] && ! livre "$PORTA"; then
    falha "porta $PORTA ocupada:"; ss -ltnpH | grep -E "[:.]$PORTA\s" || true; exit 1
  fi
elif [ -n "$ATUAL" ] && [ "$ATUAL" -gt 1024 ] && { do_album "$ATUAL" || livre "$ATUAL"; }; then
  PORTA="$ATUAL"
else
  P=8765; while [ "$P" -le 65000 ] && ! livre "$P"; do P=$((P+1)); done; PORTA="$P"
fi
if [ "$PORTA" != "$ATUAL" ]; then
  sed -i "s/^PORTA=.*/PORTA=$PORTA/" "$ENV_FILE"; systemctl restart album; ok "álbum movido para a porta $PORTA"
fi
grep -q '^HOST=' "$ENV_FILE" || echo "HOST=127.0.0.1" >> "$ENV_FILE"
grep -q '^DOMINIO=' "$ENV_FILE" && sed -i "s/^DOMINIO=.*/DOMINIO=$DOMINIO/" "$ENV_FILE" || echo "DOMINIO=$DOMINIO" >> "$ENV_FILE"
systemctl is-active --quiet album || systemctl restart album
for i in $(seq 1 10); do curl -fsS "http://127.0.0.1:$PORTA/api/state" >/dev/null 2>&1 && break; sleep 1; done
if curl -fsS "http://127.0.0.1:$PORTA/api/state" >/dev/null 2>&1; then ok "álbum respondendo em 127.0.0.1:$PORTA"
else falha "o álbum não responde na porta $PORTA"; journalctl -u album -n 25 --no-pager; exit 1; fi

# ---------- 2. servidor web na frente (portas 80/443)
if   systemctl is-active --quiet nginx   2>/dev/null; then WEB=nginx
elif systemctl is-active --quiet apache2 2>/dev/null; then WEB=apache
elif systemctl is-active --quiet caddy   2>/dev/null; then WEB=caddy
elif escutando 80 || escutando 443; then WEB=outro
else
  echo "==> Nenhum servidor web encontrado: instalando Nginx"
  apt-get update -y >/dev/null; DEBIAN_FRONTEND=noninteractive apt-get install -y nginx >/dev/null; WEB=nginx
fi
echo "==> Proxy reverso via $WEB: $DOMINIO -> 127.0.0.1:$PORTA"

case "$WEB" in
nginx)
  V6="    listen [::]:80;"; [ -s /proc/net/if_inet6 ] || V6="    # IPv6 indisponível nesta VPS"
  cat > /etc/nginx/sites-available/album <<EOF
# $DOMINIO -> Álbum de Fotos (127.0.0.1:$PORTA) — gerado por proxy_album.sh
server {
    listen 80;
$V6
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
  # se o certbot já tinha configurado HTTPS antes, atualiza a porta também no bloco 443
  sed -i -E "s#proxy_pass http://127\.0\.0\.1:[0-9]+;#proxy_pass http://127.0.0.1:$PORTA;#" /etc/nginx/sites-available/album
  ln -sf /etc/nginx/sites-available/album /etc/nginx/sites-enabled/album
  nginx -t >/dev/null 2>&1 || { nginx -t; exit 1; }
  systemctl reload nginx; ok "Nginx configurado"
  CERT=nginx;;
apache)
  a2enmod proxy proxy_http headers >/dev/null
  cat > /etc/apache2/sites-available/album.conf <<EOF
# $DOMINIO -> Álbum de Fotos (127.0.0.1:$PORTA) — gerado por proxy_album.sh
<VirtualHost *:80>
    ServerName $DOMINIO
    ProxyPreserveHost On
    ProxyPass / http://127.0.0.1:$PORTA/ flushpackets=on
    ProxyPassReverse / http://127.0.0.1:$PORTA/
    ProxyTimeout 600
    LimitRequestBody 0
</VirtualHost>
EOF
  [ -f /etc/apache2/sites-available/album-le-ssl.conf ] && sed -i -E "s#127\.0\.0\.1:[0-9]+/#127.0.0.1:$PORTA/#g" /etc/apache2/sites-available/album-le-ssl.conf
  a2ensite album >/dev/null; apache2ctl configtest >/dev/null 2>&1 || { apache2ctl configtest; exit 1; }
  systemctl reload apache2; ok "Apache configurado"
  CERT=apache;;
caddy)
  mkdir -p /etc/caddy/sites
  printf '# gerado por proxy_album.sh\n%s {\n    reverse_proxy 127.0.0.1:%s {\n        flush_interval -1\n    }\n    request_body {\n        max_size 2GB\n    }\n}\n' "$DOMINIO" "$PORTA" > /etc/caddy/sites/album.caddy
  grep -qs 'import sites/\*' /etc/caddy/Caddyfile || echo 'import sites/*' >> /etc/caddy/Caddyfile
  caddy validate --config /etc/caddy/Caddyfile >/dev/null 2>&1 || { caddy validate --config /etc/caddy/Caddyfile; exit 1; }
  systemctl reload caddy; ok "Caddy configurado (HTTPS automático)"
  CERT="";;
outro)
  falha "as portas 80/443 são de outro programa (Docker/Traefik/etc.):"
  ss -ltnpH | grep -E '[:.](80|443)\s' || true
  echo "    Configure nele: $DOMINIO  ->  http://127.0.0.1:$PORTA  (ou http://172.17.0.1:$PORTA de dentro do Docker, com HOST=0.0.0.0 em $ENV_FILE)"
  exit 1;;
esac

# ---------- 3. teste local pelo nome do domínio
if curl -fsS -H "Host: $DOMINIO" "http://127.0.0.1/api/state" 2>/dev/null | grep -q '"version"'; then
  ok "http://$DOMINIO responde com o álbum (teste local)"
else
  # pode já estar redirecionando para HTTPS
  if curl -fsSk --resolve "$DOMINIO:443:127.0.0.1" "https://$DOMINIO/api/state" 2>/dev/null | grep -q '"version"'; then
    ok "https://$DOMINIO responde com o álbum (teste local)"
  else
    falha "o servidor web não está entregando o álbum para $DOMINIO — confira se outro site usa o mesmo server_name"
  fi
fi

# ---------- 4. DNS
IP_DNS=$(getent ahostsv4 "$DOMINIO" 2>/dev/null | awk 'NR==1{print $1}' || true)
IPS_LOCAIS=" $(hostname -I 2>/dev/null || true) "
if [ -z "$IP_DNS" ]; then
  falha "$DOMINIO ainda não existe no DNS. Crie o registro A: album -> 159.223.22.82"; HTTPS=0
elif [[ "$IPS_LOCAIS" == *" $IP_DNS "* ]] || [ "$IP_DNS" = "159.223.22.82" ]; then
  ok "DNS: $DOMINIO -> $IP_DNS"
else
  falha "DNS: $DOMINIO aponta para $IP_DNS, não para esta VPS ($IPS_LOCAIS)"; HTTPS=0
fi

# ---------- 5. HTTPS
if [ "$HTTPS" = 1 ] && [ -n "$CERT" ]; then
  echo "==> HTTPS"
  DEBIAN_FRONTEND=noninteractive apt-get install -y certbot "python3-certbot-$CERT" >/dev/null 2>&1 || true
  if [ -n "$EMAIL" ]; then M="-m $EMAIL"; else M="--register-unsafely-without-email"; fi
  if certbot --"$CERT" -d "$DOMINIO" --non-interactive --agree-tos $M --redirect --keep-until-expiring >/dev/null 2>&1; then
    ok "certificado HTTPS ativo"
  else
    falha "certbot falhou — rode manualmente: certbot --$CERT -d $DOMINIO"
  fi
fi
command -v ufw >/dev/null && ufw status | grep -q active && { ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null; }

# ---------- 6. teste final
echo
if curl -fsS --max-time 10 "https://$DOMINIO/api/state" 2>/dev/null | grep -q '"version"'; then
  echo "Pronto! https://$DOMINIO abre o álbum (porta interna $PORTA)."
elif curl -fsS --max-time 10 "http://$DOMINIO/api/state" 2>/dev/null | grep -q '"version"'; then
  echo "Pronto! http://$DOMINIO abre o álbum (porta interna $PORTA). HTTPS ainda pendente."
else
  echo "Configurado: $DOMINIO -> 127.0.0.1:$PORTA. O acesso externo começa assim que o DNS propagar."
fi
