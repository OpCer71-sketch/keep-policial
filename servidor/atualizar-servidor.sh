#!/usr/bin/env bash
# Keep Policial - instala a versão nova do servidor baixada do GitHub.
#
# O próprio servidor consulta as Releases do repositório (ao iniciar e uma vez
# por dia), baixa e confere o arquivo novo em /var/lib/keeppolicial/atualizacao.
# Quando o administrador clica em "Instalar agora" no painel, é criado o arquivo
# de pedido INSTALAR; o systemd (keeppolicial-atualizar.path) percebe e roda
# este script como root, que troca o programa e reinicia o servidor.
#
# Segurança: a pasta de atualização pertence ao usuário do serviço, então nada
# nela é de confiança. Os arquivos são copiados (sem seguir links) para uma área
# só do root e é a CÓPIA que tem a assinatura conferida e é instalada, com a
# chave pública guardada pelo instalar.sh em /opt/keeppolicial.
#
# Também pode ser rodado à mão:  sudo keeppolicial-atualizar
set -euo pipefail

DIR_APP=/opt/keeppolicial
DIR_DADOS=/var/lib/keeppolicial
USUARIO_SVC=keeppolicial
A="$DIR_DADOS/atualizacao"
PEDIDO="$A/INSTALAR"
ATUAL="$DIR_APP/keep_servidor.py"
CHAVE="$DIR_APP/chave-publica-release.pem"
# Saúde: precisa responder várias vezes seguidas, com o mesmo processo.
TENTATIVAS_SAUDE=30
SAUDE_SEGUIDAS=5
ESPERA_SAUDE=2

if [ "$(id -u)" -ne 0 ]; then
    echo "Execute como administrador:  sudo keeppolicial-atualizar"
    exit 1
fi

registrar() {  # registrar ok|erro "mensagem"
    # Grava num arquivo novo e renomeia: um link plantado no lugar é substituído,
    # nunca seguido.
    python3 -I - "$DIR_DADOS" "$USUARIO_SVC" "$1" "$2" <<'PY' || echo "Aviso: não foi possível gravar o resultado."
import datetime, json, os, pwd, secrets, sys
dados, usuario, situacao, mensagem = sys.argv[1:]
PASTA = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
d = os.open("atualizacao", PASTA, dir_fd=os.open(dados, PASTA))
tmp = ".res-" + secrets.token_hex(8)
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=d)
try:
    pw = pwd.getpwnam(usuario)
    os.fchown(fd, pw.pw_uid, pw.pw_gid)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"situacao": situacao, "mensagem": mensagem,
                   "em": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                  f, ensure_ascii=False)
    os.replace(tmp, "resultado.json", src_dir_fd=d, dst_dir_fd=d)
except BaseException:
    os.unlink(tmp, dir_fd=d)
    raise
PY
    echo "$2"
}

remover_pedido() {
    python3 -I - "$DIR_DADOS" <<'PY' || true
import os, stat, sys
PASTA = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
base = os.open(sys.argv[1], PASTA)
if stat.S_ISLNK(os.stat("atualizacao", dir_fd=base, follow_symlinks=False).st_mode):
    os.unlink("atualizacao", dir_fd=base)  # apaga só o link, não o destino
else:
    d = os.open("atualizacao", PASTA, dir_fd=base)
    try:
        os.unlink("INSTALAR", dir_fd=d)
    except FileNotFoundError:
        pass
    except IsADirectoryError:
        os.rmdir("INSTALAR", dir_fd=d)
PY
}

copiar_para_area_root() {  # copiar_para_area_root destino
    python3 -I - "$DIR_DADOS" "$1" <<'PY'
import os, stat, sys
dados, destino = sys.argv[1:]
PASTA = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
d = os.open("atualizacao", PASTA, dir_fd=os.open(dados, PASTA))
for nome, limite in (("keep_servidor.py", 5 * 1024 * 1024), ("SHA256SUMS", 65536),
                     ("SHA256SUMS.sig", 4096)):
    fd = os.open(nome, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        sys.exit("arquivo irregular: " + nome)
    with os.fdopen(fd, "rb") as f:
        conteudo = f.read(limite + 1)
    if len(conteudo) > limite:
        sys.exit("arquivo grande demais: " + nome)
    with open(os.path.join(destino, nome), "xb") as f:
        f.write(conteudo)
PY
}

versao_de() {
    sed -n 's/^VERSAO = "\([0-9.]*\)".*/\1/p' "$1" | head -1
}

mais_nova() {  # mais_nova nova atual
    python3 -I -c 'import sys
def t(v):
    n = [int(x) for x in v.split(".") if x]
    return tuple((n + [0, 0, 0])[:4 if len(n) > 3 else 3])
sys.exit(0 if sys.argv[1] and t(sys.argv[1]) > t(sys.argv[2]) else 1)' "$1" "$2"
}

responde() {  # responde versão: o /api/info local devolve essa versão?
    python3 -I - "$DIR_DADOS" "$1" <<'PY' 2>/dev/null
import http.client, ipaddress, json, os, ssl, stat, sys
dados, versao = sys.argv[1:]
porta, host = 8443, "127.0.0.1"
try:
    fd = os.open(os.path.join(dados, "config.json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if stat.S_ISREG(os.fstat(fd).st_mode):
        cfg = json.loads(os.read(fd, 65536).decode("utf-8"))
        porta = int(cfg.get("porta", porta))
        endereco = ipaddress.ip_address(cfg.get("endereco", "0.0.0.0"))
        if not endereco.is_unspecified:
            host = str(endereco)
except (OSError, ValueError, TypeError):
    pass
# Certificado autoassinado: aqui só interessa se o servidor responde.
ctx = ssl._create_unverified_context()
c = http.client.HTTPSConnection(host, porta, timeout=5, context=ctx)
c.request("GET", "/api/info")
r = c.getresponse()
info = json.loads(r.read(65536).decode("utf-8"))
sys.exit(0 if r.status == 200 and info.get("versao") == versao else 1)
PY
}

saudavel() {  # saudavel versão
    local i pid anterior="" seguidas=0
    for ((i = 0; i < TENTATIVAS_SAUDE; i++)); do
        sleep "$ESPERA_SAUDE"
        pid="$(systemctl show -p MainPID --value keeppolicial.service 2>/dev/null || true)"
        if systemctl is-active --quiet keeppolicial.service && responde "$1"; then
            if [ "$pid" = "$anterior" ]; then seguidas=$((seguidas + 1)); else seguidas=1; fi
            anterior="$pid"
            if [ "$seguidas" -ge "$SAUDE_SEGUIDAS" ]; then return 0; fi
        else
            seguidas=0
        fi
    done
    return 1
}

# Rodado à mão sem pedido pendente: consulta o GitHub e pede a instalação.
if [ ! -e "$PEDIDO" ] && [ -t 1 ]; then
    sudo -u "$USUARIO_SVC" env KEEP_DADOS="$DIR_DADOS" \
        python3 "$ATUAL" atualizacao --instalar || true
fi
if [ ! -e "$PEDIDO" ] && [ ! -L "$PEDIDO" ]; then
    echo "Nenhuma instalação pendente."
    exit 0
fi

TMP=""
trap 'if [ -n "$TMP" ]; then rm -rf "$TMP"; fi; remover_pedido' EXIT
TMP="$(mktemp -d "$DIR_APP/.novo.XXXXXX")"  # só o root entra aqui

falhar() {
    registrar erro "$1 Instalação cancelada."
    exit 1
}

[ -f "$CHAVE" ] || falhar "Chave de conferência não instalada (rode o instalar.sh)."
copiar_para_area_root "$TMP" || falhar "Arquivos da atualização ausentes ou inválidos (no painel, clique em 'Verificar agora')."
openssl dgst -sha256 -verify "$CHAVE" -signature "$TMP/SHA256SUMS.sig" "$TMP/SHA256SUMS" \
    >/dev/null 2>&1 || falhar "Assinatura da atualização inválida."

NOVO="$TMP/keep_servidor.py"
ESPERADO="$(sed -n 's/^\([0-9a-fA-F]\{64\}\)[[:space:]]\+\*\?keep_servidor\.py[[:space:]]*$/\1/p' "$TMP/SHA256SUMS" | head -1 | tr 'A-F' 'a-f')"
OBTIDO="$(sha256sum "$NOVO" | cut -d' ' -f1)"
if [ -z "$ESPERADO" ] || [ "$ESPERADO" != "$OBTIDO" ]; then
    falhar "SHA-256 do arquivo não confere com o assinado."
fi
# Confere a sintaxe (compile não executa o código).
python3 -I -c 'import sys;compile(open(sys.argv[1],encoding="utf-8").read(),"keep_servidor.py","exec")' "$NOVO" \
    || falhar "Arquivo novo com erro de sintaxe."

VERSAO_NOVA="$(versao_de "$NOVO")"
VERSAO_ATUAL="$(versao_de "$ATUAL")"
# Impede voltar a uma versão antiga (e assinada) com falhas já corrigidas.
mais_nova "$VERSAO_NOVA" "$VERSAO_ATUAL" \
    || falhar "A versão baixada ($VERSAO_NOVA) não é mais nova que a instalada ($VERSAO_ATUAL)."

cp -p "$ATUAL" "$ATUAL.anterior"
install -m 644 "$NOVO" "$ATUAL.novo"
mv -f "$ATUAL.novo" "$ATUAL"
systemctl restart keeppolicial.service || true
if saudavel "$VERSAO_NOVA"; then
    registrar ok "Servidor atualizado para a versão $VERSAO_NOVA."
else
    install -m 644 "$ATUAL.anterior" "$ATUAL"
    systemctl reset-failed keeppolicial.service 2>/dev/null || true
    systemctl restart keeppolicial.service || true
    if saudavel "$VERSAO_ATUAL"; then
        registrar erro "A versão $VERSAO_NOVA não funcionou; a versão anterior foi restaurada. Veja: journalctl -u keeppolicial"
    else
        registrar erro "A versão $VERSAO_NOVA não funcionou e a anterior foi recolocada, mas o servidor não responde. Veja: journalctl -u keeppolicial"
    fi
    exit 1
fi
