# Álbum de Fotos — app standalone

Um álbum de fotos e vídeos que roda no seu computador. Ele lê uma pasta que você escolhe, organiza tudo automaticamente por data e abre no navegador (inclusive no celular, se estiver na mesma rede Wi-Fi).

## Como iniciar

1. Instale o **Python 3.8 ou mais recente**: https://www.python.org/downloads/ (no Windows, marque "Add Python to PATH").
2. (Recomendado) Instale o Pillow para miniaturas rápidas: `pip install pillow`
   - Fotos HEIC de iPhone: `pip install pillow-heif`
   - Miniaturas de vídeos: instale o **ffmpeg** e coloque-o no PATH.
3. Abra o app:
   - **Windows:** clique duas vezes em `iniciar.bat`
   - **macOS:** clique duas vezes em `iniciar.command`
   - **Linux:** rode `./iniciar.sh` (ou `python3 album.py`)
4. O navegador abre em `http://127.0.0.1:8765`. Na primeira tela, crie o administrador e escolha a pasta das fotos.

### No Mac: biblioteca do app Fotos como padrão

No macOS, o álbum usa automaticamente a **biblioteca do app Fotos** (`~/Pictures/Photos Library.photoslibrary`). Para abrir, clique duas vezes em `iniciar.command` ou rode `python3 album.py`.

- **Permissão, feita uma vez:** em *Ajustes do Sistema → Privacidade e Segurança → Acesso Total ao Disco*, ative o **Terminal**. Sem isso, o macOS bloqueia a leitura da biblioteca, e o álbum avisa na tela.
- **Nomes e datas originais:** o álbum lê o banco do Fotos (só uma cópia, sem tocar no original) e mostra `IMG_0001.HEIC`, `Praia.jpg` etc. com a data registrada pelo app.
- **O que fica de fora:** fotos **ocultas**, as que estão na **lixeira** e os vídeos curtos das **Live Photos**.
- **Favoritas:** as favoritas do Fotos formam o álbum compartilhado *"Favoritas do app Fotos"*, atualizado a cada escaneamento.
- **HEIC:** as fotos do iPhone viram miniaturas e são exibidas pelo `sips`, que já vem no macOS. Não é preciso instalar nada.
- **Segurança:** a biblioteca **nunca é alterada**. O organizador só permite *Copiar* para uma pasta fora dela, já com pastas por data e os nomes originais.
- **iCloud:** se o Fotos estiver em *Otimizar Armazenamento do Mac*, os originais ficam na nuvem e não aparecem. Para ter todas as fotos, ative *Fotos → Ajustes → iCloud → Baixar Originais para este Mac*.

Para usar outra pasta, rode `python3 album.py --dir /caminho` ou troque em *Configurações → Biblioteca*. Para voltar à biblioteca do Fotos, rode `python3 album.py --fotos-mac`.

### Opções de linha de comando

| Opção | Efeito |
|---|---|
| `--dir "D:\Fotos"` | Define a pasta de mídia |
| `--lan` | Permite o acesso de outros aparelhos da rede (o endereço aparece no terminal) |
| `--port 9000` | Muda a porta |
| `--data PASTA` | Muda o local onde os dados do app ficam salvos |
| `--no-browser` | Não abre o navegador automaticamente |
| `--fotos-mac` | Usa a biblioteca do app Fotos do Mac como pasta de mídia |
| `--porta-fixa` | Encerra com erro se a porta estiver ocupada, em vez de tentar a próxima |

## Recursos

- **Configuração e registro persistentes:** configurações, usuários, preferências, favoritos, álbuns, índice de mídias e registro de atividades ficam em `album_dados/album.db` (SQLite). Tudo continua igual depois de fechar e abrir o app, e vale para todos os usuários.
- **Usuários:** administrador e usuários comuns, cadastro aberto (pode ser desligado), sessão lembrada por 30 dias, troca de senha e gerenciamento de contas pelo administrador.
- **Preferências por usuário:** tema claro/escuro, tamanho das miniaturas, agrupamento por dia/mês/ano, ordem e tempo da apresentação de slides.
- **Organização automática por data:** a data vem do EXIF da foto, depois dos metadados do vídeo, depois do nome do arquivo (`IMG_20230514_…`, `WhatsApp Image 2020-02-29 at …`) e, por último, da data de modificação do arquivo. O administrador pode corrigir datas manualmente.
- **Linha do tempo:** anos e meses na barra lateral, com contagem.
- **Visualizador:** setas do teclado, gestos de deslizar, pinça e toque duplo para zoom, roda do mouse, apresentação de slides, faixa de miniaturas, painel de informações e download.
- **Álbuns** compartilhados ou privados, **favoritos** individuais, seleção múltipla (Ctrl/Shift+clique ou toque longo no celular) e busca por nome ou pasta.
- **Monitoramento da pasta:** novas fotos são detectadas automaticamente (o intervalo é configurável).
- **Organizador de arquivos:** move ou copia os arquivos no disco para pastas como `2024/07-Julho`, com prévia antes de executar. Ao mover, os álbuns e favoritos são mantidos.

## Atalhos do visualizador

`←` `→` navegar · `Espaço` apresentação de slides ou play/pause · `F` favorito · `I` informações · `+` `-` `0` zoom · `Esc` fechar

## Formatos

Fotos: jpg, png, gif, webp, bmp, avif, heic*, tif*  ·  Vídeos: mp4, mov, m4v, webm, mkv, 3gp (avi, wmv e mts são listados, mas o navegador pode não reproduzi-los; nesses casos use o botão de download).
\* convertidos para exibição quando o Pillow está instalado.

## Segurança

Por padrão, o app só aceita conexões do próprio computador. Com `--lan`, qualquer pessoa da rede pode abrir a página. Por isso, desligue o "cadastro aberto" em Configurações → Geral se não quiser novas contas. Os arquivos só são servidos a usuários logados.

## Enviar fotos (arrastar e soltar)

- **No computador:** arraste fotos, vídeos ou **pastas inteiras** para qualquer ponto da janela do álbum. Também dá para usar o botão **Enviar**.
- **No celular:** toque em **Enviar** e escolha fotos da galeria ou da câmera.
- Cada arquivo mostra o progresso, e são enviados até 3 arquivos ao mesmo tempo. Os envios podem ser cancelados.
- **Organização por data:** os arquivos vão para `Enviadas/AAAA/MM` dentro da pasta de mídia. A data vem do EXIF, ou da data original do arquivo. O padrão da pasta pode ser trocado em *Configurações → Geral* (`{Y}` ano, `{m}` mês, `{M}` mês por extenso, `{d}` dia, `{u}` usuário).
- **Direto num álbum:** com um álbum aberto, os arquivos soltos entram nele.
- **Sem duplicatas:** se o mesmo arquivo (mesmo conteúdo) for enviado de novo, ele é reconhecido e não é duplicado.
- **Quem pode enviar:** ninguém, só administradores ou todos (*Configurações → Geral*). O limite padrão é de 2 GB por arquivo.
- **Pastas somente leitura:** a biblioteca do app Fotos do Mac e outras pastas sem permissão de escrita não recebem envios, e o álbum explica o motivo. Na VPS, use a pasta comum (`deploy/criar_pasta_albuns.sh`), que já tem permissão de escrita.

## Instalar na VPS (album.m3d.pro)

O app roda numa **porta própria, acima de 1024, que nenhum outro serviço da VPS usa**. O subdomínio `album.m3d.pro` chega pelo Nginx ou Apache (portas 80/443, com HTTPS), que repassa as requisições para essa porta.

1. No DNS de `m3d.pro`, crie um registro **A**: `album` → `159.223.22.82`.
2. Na VPS, via SSH:
   ```bash
   git clone https://github.com/LACibermedicina/album_fotos.git
   cd album_fotos
   sudo bash deploy/instalar_vps.sh                  # escolhe sozinho a primeira porta livre a partir de 8765
   sudo bash deploy/instalar_vps.sh --porta 8790     # ou define a porta
   ```
3. Abra `https://album.m3d.pro` e crie o administrador.

| Opção | Efeito |
|---|---|
| `--porta N` | Usa a porta N (1025–65535). O instalador recusa a porta se ela já estiver em uso e mostra qual programa a ocupa |
| `--pasta CAMINHO` | Pasta das fotos. Sem essa opção, o instalador procura a pasta Fotos do medph7 |
| `--dominio NOME` | Padrão: `album.m3d.pro` |
| `--email EMAIL` | E-mail do certificado HTTPS |
| `--expor-porta` | Também libera o acesso direto por `http://album.m3d.pro:PORTA` (sem HTTPS) |

Para verificar se uma porta está livre, o instalador confere os programas escutando (`ss`), as configurações do Nginx e do Apache e os containers Docker. Ao rodar o instalador de novo, ele mantém a mesma porta.

A porta escolhida fica salva em `/etc/album.env`. O app roda com `--porta-fixa`: se alguém ocupar a porta, ele mostra um erro em vez de trocar de porta sozinho e deixar o subdomínio apontando para a porta errada. As fotos são lidas **somente para leitura**.

Para trocar a porta depois, rode `sudo bash deploy/instalar_vps.sh --porta NOVA`.

Para atualizar o app:
```bash
cd album_fotos && git pull && sudo install -m 644 album.py /opt/album/album.py && sudo systemctl restart album
```

## Proxy reverso: album.m3d.pro → porta do álbum

O script `deploy/proxy_album.sh` faz o `album.m3d.pro` abrir o álbum, que roda numa porta interna acima de 1024 e livre. O `instalar_vps.sh` já chama esse script, mas ele também pode ser rodado sozinho, a qualquer momento:

```bash
sudo bash deploy/proxy_album.sh                 # valida a porta atual (ou escolhe uma livre) e configura o proxy
sudo bash deploy/proxy_album.sh --porta 8790    # muda o álbum para a porta 8790 e atualiza o proxy
sudo bash deploy/proxy_album.sh --sem-https     # só HTTP (enquanto o DNS propaga)
```

O que ele faz:

1. Confere se a porta pertence ao processo do álbum. Se estiver ocupada por outro programa, escolhe outra livre (o teste cobre `ss`, Nginx, Apache, Caddy e Docker) e grava em `/etc/album.env`.
2. Detecta o servidor web que já atende as portas 80/443 (**Nginx**, **Apache** ou **Caddy**) e cria só o site `album.m3d.pro` → `127.0.0.1:PORTA`, sem mexer no medph7 nem nos outros sites.
3. Testa localmente se `album.m3d.pro` entrega o álbum, confere se o DNS aponta para a VPS e ativa o HTTPS (Let's Encrypt).
4. Mostra ✓ ou ✗ em cada etapa, para você saber exatamente o que falta.

## Pasta comum para os álbuns

O script `deploy/criar_pasta_albuns.sh` cria uma pasta compartilhada (padrão `/srv/albuns`) onde várias pessoas podem enviar fotos:

```bash
sudo bash deploy/criar_pasta_albuns.sh \
  --subpastas "Família,Viagens,Eventos" \
  --usuario maria --usuario joao \
  --incluir /var/www/medph7.m3d.pro/Fotos:medph7
```

- Cria o grupo `albuns`. Os membros desse grupo podem enviar, renomear e organizar fotos, e os arquivos novos herdam as permissões automaticamente (setgid + ACL).
- `--incluir` mostra uma pasta já existente, como as Fotos do medph7, como subpasta **somente leitura**. Ela continua no lugar original, e a montagem fica salva no `/etc/fstab`.
- `--web` também dá ao servidor web (`www-data`) permissão de escrita.
- Se o álbum já estiver instalado, o script troca a pasta dele para a pasta comum e reinicia o serviço. Se ainda não estiver, instale apontando para ela: `sudo bash deploy/instalar_vps.sh --pasta /srv/albuns`.

Para enviar fotos: `scp -r MinhasFotos usuario@159.223.22.82:/srv/albuns/Família/`, ou use SFTP (FileZilla/WinSCP) com um usuário do grupo.

## Estrutura

| Arquivo | Para que serve |
|---|---|
| `album.py` | O app inteiro (servidor + interface), sem dependências obrigatórias |
| `iniciar.bat` / `iniciar.command` / `iniciar.sh` | Abre o app no Windows / Mac / Linux |
| `deploy/instalar_vps.sh` | Instalação na VPS com proxy reverso e HTTPS |
| `deploy/proxy_album.sh` | Proxy reverso album.m3d.pro → porta interna livre, com testes e HTTPS |
| `deploy/criar_pasta_albuns.sh` | Cria a pasta comum dos álbuns com permissões compartilhadas |
| `demo/index.html` | Demonstração estática com dados de exemplo (abre direto no navegador) |
