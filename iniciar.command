#!/bin/bash
# Clique duas vezes no Finder para abrir o Álbum de Fotos (usa a biblioteca do app Fotos por padrão)
cd "$(dirname "$0")"
exec python3 album.py "$@"
