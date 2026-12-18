#!/usr/bin/env bash
# Cria uma PASTA COMUM para os álbuns na VPS, com permissões compartilhadas:
#  - grupo "albuns": todos os membros podem enviar, renomear e organizar fotos
#  - arquivos novos herdam o grupo e as permissões (setgid + ACL padrão)
#  - o app (usuário "album") lê e organiza tudo; se já instalado, passa a usar esta pasta
#  - opcional: inclui pastas existentes (ex.: Fotos do medph7) como subpastas somente leitura
#
# Uso (como root):
#   sudo bash deploy/criar_pasta_albuns.sh [opções]
#
# Opções:
#   --pasta CAMINHO        pasta comum (padrão: /srv/albuns)
#   --usuario NOME         adiciona um usuário Linux ao grupo (pode repetir)
#   --subpastas "A,B,C"    cria subpastas iniciais (ex.: "Família,Viagens,Eventos")
#   --incluir ORIGEM[:NOME] monta uma pasta existente dentro da comum, somente leitura (pode repetir)
#                          ex.: --incluir /var/www/medph7.m3d.pro/Fotos:medph7
#   --web                  dá acesso de escrita também ao servidor web (www-data)
#   --nao-aplicar          não altera a configuração do álbum (/etc/album.env)
set -euo pipefail

PASTA=/srv/albuns; GRUPO=albuns; USUARIOS=(); SUBS=""; INCLUIR=(); WEB=0; APLICAR=1
while [ $# -gt 0 ]; do
  case "$1" in
    --pasta) PASTA="$2"; shift 2;;
    --usuario) USUARIOS+=("$2"); shift 2;;
    --subpastas) SUBS="$2"; shift 2;;
    --incluir) INCLUIR+=("$2"); shift 2;;
    --web) WEB=1; shift;;
    --nao-aplicar) APLICAR=0; shift;;
    -h|--help) sed -n '2,22p' "$0"; exit 0;;
    *) echo "Opção desconhecida: $1 (use --help)"; exit 1;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "Rode como root (sudo)."; exit 1; }
case "$PASTA" in /|/etc*|/usr*|/bin*|/sbin*|/lib*|/proc*|/sys*|/dev*|/boot*) echo "Pasta não permitida: $PASTA"; exit 1;; esac
command -v setfacl >/dev/null || { apt-get update -y >/dev/null; DEBIAN_FRONTEND=noninteractive apt-get install -y acl >/dev/null; }

# ---------- grupo e membros
getent group "$GRUPO" >/dev/null || groupadd --system "$GRUPO"
MEMBROS=()
id album >/dev/null 2>&1 && MEMBROS+=(album)
[ "$WEB" = 1 ] && id www-data >/dev/null 2>&1 && MEMBROS+=(www-data)
[ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ] && MEMBROS+=("$SUDO_USER")
for U in ${USUARIOS[@]+"${USUARIOS[@]}"}; do
  id "$U" >/dev/null 2>&1 || { echo "!! Usuário Linux inexistente: $U (crie com: adduser $U)"; continue; }
  MEMBROS+=("$U")
done
for U in ${MEMBROS[@]+"${MEMBROS[@]}"}; do usermod -aG "$GRUPO" "$U"; echo "    + $U no grupo $GRUPO"; done

# ---------- pasta comum
echo "==> Criando $PASTA"
mkdir -p "$PASTA"
chown root:"$GRUPO" "$PASTA"
chmod 2775 "$PASTA"                                  # setgid: tudo criado dentro herda o grupo
find "$PASTA" -xdev -type d -exec chmod g+rwxs {} + 2>/dev/null || true
setfacl -R -m g:"$GRUPO":rwX "$PASTA" 2>/dev/null || true
setfacl -R -d -m g:"$GRUPO":rwX -d -m o::rX "$PASTA" 2>/dev/null || true
id album >/dev/null 2>&1 && { setfacl -R -m u:album:rwX "$PASTA" 2>/dev/null || true; setfacl -R -d -m u:album:rwX "$PASTA" 2>/dev/null || true; }
P="$PASTA"; while [ "$P" != "/" ]; do P="$(dirname "$P")"; chmod o+x "$P" 2>/dev/null || true; done

if [ -n "$SUBS" ]; then
  IFS=',' read -ra LISTA <<< "$SUBS"
  for S in "${LISTA[@]}"; do
    S="$(echo "$S" | sed 's#^[[:space:]]*##;s#[[:space:]]*$##;s#[/\\]#-#g')"
    [ -n "$S" ] || continue
    mkdir -p "$PASTA/$S"; chgrp "$GRUPO" "$PASTA/$S"; chmod 2775 "$PASTA/$S"
    echo "    + subpasta: $S"
  done
fi

# ---------- incluir pastas existentes (somente leitura, via bind mount persistente)
for ITEM in ${INCLUIR[@]+"${INCLUIR[@]}"}; do
  ORIG="${ITEM%%:*}"; NOME="${ITEM#*:}"; [ "$NOME" = "$ITEM" ] && NOME="$(basename "$ORIG")"
  [ -d "$ORIG" ] || { echo "!! Pasta a incluir não existe: $ORIG"; continue; }
  ORIG="$(cd "$ORIG" && pwd)"; DEST="$PASTA/$NOME"
  case "$ORIG/" in "$PASTA"/*) echo "!! $ORIG já está dentro de $PASTA"; continue;; esac
  mkdir -p "$DEST"
  setfacl -R -m u:album:rX "$ORIG" 2>/dev/null || true
  setfacl -R -d -m u:album:rX "$ORIG" 2>/dev/null || true
  if ! mountpoint -q "$DEST"; then
    if ! { mount --bind "$ORIG" "$DEST" && mount -o remount,bind,ro "$DEST"; }; then
      echo "!! Não foi possível montar $ORIG em $DEST"; continue
    fi
  fi
  grep -qsE "^[^#]*[[:space:]]${DEST}[[:space:]]" /etc/fstab || echo "$ORIG $DEST none bind,ro 0 0" >> /etc/fstab
  echo "    + incluída (somente leitura): $ORIG -> $DEST"
done

# ---------- apontar o álbum para a pasta comum
if [ "$APLICAR" = 1 ] && [ -f /etc/album.env ]; then
  sed -i "s#^MIDIA=.*#MIDIA=\"$PASTA\"#" /etc/album.env
  systemctl restart album && echo "==> Álbum reiniciado usando $PASTA (escaneamento automático em andamento)"
elif [ "$APLICAR" = 1 ]; then
  echo "==> Álbum ainda não instalado. Instale apontando para esta pasta:"
  echo "    sudo bash deploy/instalar_vps.sh --pasta $PASTA"
fi

echo
echo "Pasta comum pronta: $PASTA"
echo "  Grupo com escrita: $GRUPO  (membros: $(getent group "$GRUPO" | cut -d: -f4))"
echo "  Enviar fotos:  scp -r MinhasFotos USUARIO@159.223.22.82:$PASTA/"
echo "                 ou por SFTP (FileZilla/WinSCP) com um usuário do grupo $GRUPO"
echo "  Novo membro:   sudo usermod -aG $GRUPO NOME   (vale no próximo login)"
echo "  Fotos novas aparecem no álbum em até 5 minutos."
