#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Keep Policial - Servidor do destacamento.

Armazena as fichas de suspeitos (dados, passagens e fotos) no computador do
destacamento e as disponibiliza ao aplicativo Android por HTTPS, mediante
login com usuario e senha cadastrados aqui pelo comandante.

Usa somente a biblioteca padrao do Python 3 (ja vem no Ubuntu).

Uso rapido:
    python3 keep_servidor.py                     -> menu interativo
    python3 keep_servidor.py servir              -> inicia o servidor
    python3 keep_servidor.py usuario adicionar sd.silva --nome "Sd Silva"
    python3 keep_servidor.py --help              -> todos os comandos
"""

import argparse
import base64
import getpass
import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

VERSAO = "3.5.0"
DADOS = os.environ.get("KEEP_DADOS", "/var/lib/keeppolicial")

ARQ_CONFIG = "config.json"
ARQ_DB = "keep.db"
DIR_FOTOS = "fotos"
ARQ_CERT = "certificado.pem"
ARQ_CHAVE = "chave.pem"

# Atualizacao automatica a partir das "Releases" do repositorio no GitHub.
REPO_GITHUB = "OpCer71-sketch/keep-policial"
URL_RELEASE = "https://api.github.com/repos/%s/releases/latest" % REPO_GITHUB
ASSET_SERVIDOR = "keep_servidor.py"
ASSET_SOMAS = "SHA256SUMS"
ASSET_ASSINATURA = "SHA256SUMS.sig"
# Chave PUBLICA com que as releases sao assinadas (a privada fica so com o
# mantenedor). Mesmo que a conta do GitHub seja invadida, uma release sem a
# assinatura correta e recusada e nenhum codigo falso chega ao servidor.
CHAVE_PUBLICA_RELEASE = """-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEuMPliZVZiBvO18tLVbJ9f7l88YP7
z/ttbQsAejJ3Qhk6YB+gh85HVK6OZawpsq6Jw6Uveu9qai58ohdJGyoGmA==
-----END PUBLIC KEY-----
"""
DIR_ATUALIZACAO = "atualizacao"
ARQ_ESTADO_ATUALIZACAO = "estado.json"
# Pedido de instalacao: o servico "keeppolicial-atualizar.path" (root) vigia
# este arquivo e instala a versao baixada, reiniciando o servidor.
ARQ_PEDIDO_INSTALACAO = "INSTALAR"
ARQ_RESULTADO_INSTALACAO = "resultado.json"
MAX_BYTES_ATUALIZACAO = 5 * 1024 * 1024

# Avisos do administrador (pop-up no aplicativo)
LIMITE_TITULO_AVISO = 80
LIMITE_MENSAGEM_AVISO = 1500

CONFIG_PADRAO = {
    "nome_destacamento": "Destacamento PM",
    "endereco": "0.0.0.0",
    "porta": 8443,
    "horas_sessao": 10,
    # Painel de administracao: so responde no proprio computador (127.0.0.1).
    "porta_painel": 8480,
    # Endereco pelo qual os celulares chegam ao servidor pela internet
    # (ex.: nome do Tailscale ou DuckDNS). Apenas exibido no painel.
    "endereco_publico": "",
}

# Limites de campos (caracteres)
LIMITES = {
    "nome": 150,
    "alcunha": 100,
    "cpf": 14,
    "rg": 20,
    "endereco": 300,
    "pai": 150,
    "mae": 150,
    "observacoes": 200,
}
# Campos novos da 3.2 (ficha)
CNH_CATEGORIAS = ("", "A", "B", "C", "D", "E", "AB", "AC", "AD", "AE")
STATUS_OPERACIONAL = ("", "EM_ACOMPANHAMENTO", "PRESO", "FORAGIDO", "INATIVO")
MAX_CONSULTAS_LOTE = 200
LIMITE_SYNC = 100
LIMITE_HISTORICO = 300
_contexto = threading.local()  # dispositivo do pedido em andamento (para a auditoria)
LIMITE_REDS = 30
LIMITE_DESCR_PASSAGEM = 300
MAX_PASSAGENS = 100
# Veiculos: marca, modelo, cor e placa (placa guardada sem traco, em maiusculas)
LIMITES_VEICULO = {"marca": 40, "modelo": 60, "cor": 30, "placa": 8}
MAX_VEICULOS = 20
MAX_FOTOS = 10
MAX_BYTES_FOTO = 8 * 1024 * 1024
MAX_BYTES_JSON = 128 * 1024
COMPORTAMENTOS = ("", "OBEDIENTE", "RESISTENTE_PASSIVO", "RESISTENTE_ATIVO")

# Bloqueio de login: por par usuario+IP (quem erra so trava a si mesmo) e um teto
# por usuario, somando todos os IPs, contra forca bruta distribuida.
TENTATIVAS_ANTES_BLOQUEIO = 5
MINUTOS_BLOQUEIO = 15
TETO_FALHAS_USUARIO = 30
MINUTOS_JANELA_USUARIO = 60
DIAS_IP_CONHECIDO = 90
MSG_MUITAS_TENTATIVAS = "Muitas tentativas erradas. Aguarde %d minutos." % MINUTOS_BLOQUEIO
# Contrato com o app: usuario desativado/excluido recebe 401 com este codigo.
CODIGO_REVOGADO = "acesso_revogado"
MSG_REVOGADO = "Seu acesso foi revogado pelo administrador."
# Sessoes vencidas ainda sao guardadas para reconhecer o aparelho de um usuario revogado.
DIAS_SESSAO_VENCIDA = 90
DIAS_TOKEN_REVOGADO = 365
# Acessos agregados por hora. Ao passar do limite (e a cada vez que dobra) entra
# um registro VOLUME_ANORMAL na auditoria.
LIMITES_VOLUME = {
    "SINCRONIZAR": ("itens", 500),
    "SINCRONIZAR_COMPLETA": ("pedidos", 3),
    "LISTAR_FICHAS": ("pedidos", 200),
    "VER_FOTO": ("pedidos", 200),
}
MAX_ORIGENS_HORA = 5
ITERACOES_PBKDF2 = 600_000
# Protecao extra quando o servidor fica acessivel pela internet: um mesmo IP
# que erra a senha muitas vezes (em qualquer usuario) fica bloqueado.
FALHAS_POR_IP = 20
MINUTOS_JANELA_IP = 15

_trava_login = threading.Lock()
_trava_acessos = threading.Lock()
_falhas_ip = {}
# Hash de mentira: usuario inexistente gasta o mesmo tempo que um existente,
# para nao revelar por tempo de resposta quais logins existem.
_HASH_FALSO = None

# Auditoria de falhas (erros do servidor e do aplicativo, para suporte)
MAX_FALHAS_GUARDADAS = 500
LIMITE_DETALHE_FALHA = 6000
MAX_RELATOS_APP_HORA = 30
# Encaminhamento das falhas ao desenvolvedor por um bot do Telegram (opcional).
MAX_TELEGRAM_HORA = 20
CODIGO_FALHA = re.compile(r"KP-[A-Z]{2,8}-[0-9A-F]{4,8}")
TOKEN_TELEGRAM = re.compile(r"\d{5,12}:[A-Za-z0-9_-]{30,60}")
CHAT_TELEGRAM = re.compile(r"-?\d{3,20}")
MAX_CONEXOES = 120
_conexoes = threading.BoundedSemaphore(MAX_CONEXOES)

# Backup automatico
DIR_BACKUPS = "backups"
BACKUPS_GUARDADOS = 14
HORAS_ENTRE_BACKUPS = 24


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def caminho(*partes):
    return os.path.join(DADOS, *partes)


def agora_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalizar(texto):
    texto = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in texto if not unicodedata.combining(c)).lower()


def somente_digitos(texto):
    return re.sub(r"\D", "", texto or "")


def carregar_config():
    cfg = dict(CONFIG_PADRAO)
    try:
        with open(caminho(ARQ_CONFIG), encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    return cfg


def salvar_config(cfg):
    os.makedirs(DADOS, exist_ok=True)
    # 0600: o arquivo guarda o token do bot do Telegram.
    fd = os.open(caminho(ARQ_CONFIG), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(caminho(ARQ_CONFIG), 0o600)


def hash_senha(senha):
    sal = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), sal, ITERACOES_PBKDF2)
    return "pbkdf2_sha256$%d$%s$%s" % (
        ITERACOES_PBKDF2,
        base64.b64encode(sal).decode(),
        base64.b64encode(dk).decode(),
    )


def conferir_senha(senha, armazenado):
    try:
        _, iteracoes, sal, dk = armazenado.split("$")
        calc = hashlib.pbkdf2_hmac(
            "sha256", senha.encode("utf-8"), base64.b64decode(sal), int(iteracoes)
        )
        return hmac.compare_digest(calc, base64.b64decode(dk))
    except Exception:
        return False


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def impressao_digital_certificado():
    with open(caminho(ARQ_CERT), encoding="ascii") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    h = hashlib.sha256(der).hexdigest().upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


def codigo_verificacao():
    """Versao curta da impressao digital, conferida no celular no 1o acesso."""
    h = impressao_digital_certificado().replace(":", "")[:16]
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


def enderecos_locais():
    """IPs IPv4 deste computador (rede local, Tailscale etc.)."""
    ips = []
    try:
        saida = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True,
                               text=True, timeout=5).stdout
        ips = re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", saida)
    except (OSError, subprocess.SubprocessError):
        pass
    if not ips:
        try:
            ips = socket.gethostbyname_ex(socket.gethostname())[2]
        except OSError:
            pass
    return [ip for ip in dict.fromkeys(ips) if not ip.startswith("127.")]


def texto_acesso(login, cfg, host=None):
    """Como o policial digita no app: usuario@endereco (porta omitida se padrao)."""
    host = host or cfg.get("endereco_publico") or (enderecos_locais() or ["IP-DO-SERVIDOR"])[0]
    host = re.sub(r"^https?://", "", host.strip()).rstrip("/")
    if ":" not in host and int(cfg["porta"]) != 8443:
        host += ":%s" % cfg["porta"]
    if host.endswith(":8443"):
        host = host[:-5]
    return "%s@%s" % (login, host)


# ---------------------------------------------------------------------------
# Banco de dados
# ---------------------------------------------------------------------------

ESQUEMA = """
CREATE TABLE IF NOT EXISTS usuarios (
    id INTEGER PRIMARY KEY,
    usuario TEXT UNIQUE NOT NULL,
    nome TEXT NOT NULL,
    senha_hash TEXT NOT NULL,
    papel TEXT NOT NULL DEFAULT 'usuario',
    ativo INTEGER NOT NULL DEFAULT 1,
    criado_em TEXT NOT NULL,
    termo_aceito_em TEXT,
    falhas INTEGER NOT NULL DEFAULT 0,
    bloqueado_ate REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessoes (
    token_hash TEXT PRIMARY KEY,
    usuario_id INTEGER NOT NULL,
    expira REAL NOT NULL,
    ip TEXT
);
CREATE TABLE IF NOT EXISTS suspeitos (
    id TEXT PRIMARY KEY,
    nome TEXT NOT NULL DEFAULT '',
    alcunha TEXT NOT NULL DEFAULT '',
    cpf TEXT NOT NULL DEFAULT '',
    rg TEXT NOT NULL DEFAULT '',
    endereco TEXT NOT NULL DEFAULT '',
    pai TEXT NOT NULL DEFAULT '',
    mae TEXT NOT NULL DEFAULT '',
    comportamento TEXT NOT NULL DEFAULT '',
    observacoes TEXT NOT NULL DEFAULT '',
    busca TEXT NOT NULL DEFAULT '',
    criado_por TEXT, criado_em TEXT,
    atualizado_por TEXT, atualizado_em TEXT
);
CREATE TABLE IF NOT EXISTS passagens (
    id INTEGER PRIMARY KEY,
    suspeito_id TEXT NOT NULL,
    ordem INTEGER NOT NULL,
    reds TEXT NOT NULL DEFAULT '',
    descricao TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS fotos (
    id TEXT PRIMARY KEY,
    suspeito_id TEXT NOT NULL,
    ordem INTEGER NOT NULL,
    tamanho INTEGER NOT NULL,
    criado_por TEXT, criado_em TEXT
);
CREATE TABLE IF NOT EXISTS auditoria (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    usuario TEXT,
    ip TEXT,
    acao TEXT NOT NULL,
    alvo TEXT
);
CREATE TABLE IF NOT EXISTS veiculos (
    id INTEGER PRIMARY KEY,
    suspeito_id TEXT NOT NULL,
    ordem INTEGER NOT NULL,
    marca TEXT NOT NULL DEFAULT '',
    modelo TEXT NOT NULL DEFAULT '',
    cor TEXT NOT NULL DEFAULT '',
    placa TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS avisos (
    id INTEGER PRIMARY KEY,
    titulo TEXT NOT NULL,
    mensagem TEXT NOT NULL,
    ativo INTEGER NOT NULL DEFAULT 1,
    criado_por TEXT,
    criado_em TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS avisos_ciencia (
    aviso_id INTEGER NOT NULL,
    usuario TEXT NOT NULL,
    em TEXT NOT NULL,
    PRIMARY KEY (aviso_id, usuario)
);
CREATE TABLE IF NOT EXISTS falhas (
    id INTEGER PRIMARY KEY,
    assinatura TEXT NOT NULL,
    origem TEXT NOT NULL,
    titulo TEXT NOT NULL,
    detalhe TEXT NOT NULL,
    usuario TEXT,
    versao TEXT,
    primeira_em TEXT NOT NULL,
    ultima_em TEXT NOT NULL,
    ocorrencias INTEGER NOT NULL DEFAULT 1,
    resolvida INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS dispositivos (
    usuario TEXT PRIMARY KEY,
    versao_app TEXT NOT NULL,
    ultima_em TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tentativas (
    usuario TEXT NOT NULL,
    ip TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ips_confiaveis (
    usuario TEXT NOT NULL,
    ip TEXT NOT NULL,
    em REAL NOT NULL,
    PRIMARY KEY (usuario, ip)
);
CREATE TABLE IF NOT EXISTS tokens_revogados (
    token_hash TEXT PRIMARY KEY,
    usuario_id INTEGER,
    em REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usuarios_removidos (
    usuario TEXT PRIMARY KEY,
    senha_hash TEXT NOT NULL,
    removido_em TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS acessos (
    hora TEXT NOT NULL,
    usuario TEXT NOT NULL,
    tipo TEXT NOT NULL,
    dispositivo TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    pedidos INTEGER NOT NULL,
    itens INTEGER NOT NULL,
    primeira_em TEXT NOT NULL,
    ultima_em TEXT NOT NULL,
    PRIMARY KEY (hora, usuario, tipo, dispositivo, ip)
);
CREATE TABLE IF NOT EXISTS versoes_ficha (
    id INTEGER PRIMARY KEY,
    ficha_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    editado_por TEXT,
    versao_de_por TEXT,
    versao_de_em TEXT,
    conflito INTEGER NOT NULL DEFAULT 0,
    dados TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_versoes ON versoes_ficha(ficha_id, id);
CREATE INDEX IF NOT EXISTS ix_tentativas ON tentativas(usuario, ip, ts);
CREATE INDEX IF NOT EXISTS ix_passagens ON passagens(suspeito_id);
CREATE INDEX IF NOT EXISTS ix_veiculos ON veiculos(suspeito_id);
CREATE INDEX IF NOT EXISTS ix_fotos ON fotos(suspeito_id);
"""


def abrir_db():
    db = sqlite3.connect(caminho(ARQ_DB), timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _colunas(db, tabela):
    return {r["name"] for r in db.execute("PRAGMA table_info(%s)" % tabela)}


def migrar(db):
    """Atualiza bancos de versoes anteriores sem perder dados (idempotente)."""
    novas = {
        "suspeitos": [("cnh_numero", "TEXT NOT NULL DEFAULT ''"),
                      ("cnh_categoria", "TEXT NOT NULL DEFAULT ''"),
                      ("cnh_validade", "TEXT NOT NULL DEFAULT ''"),
                      ("status", "TEXT NOT NULL DEFAULT ''"),
                      ("nascimento", "TEXT NOT NULL DEFAULT ''")],
        "falhas": [("codigo", "TEXT NOT NULL DEFAULT ''")],
        "auditoria": [("ficha_id", "TEXT NOT NULL DEFAULT ''"),
                      ("dispositivo", "TEXT NOT NULL DEFAULT ''")],
    }
    for tabela, colunas in novas.items():
        existentes = _colunas(db, tabela)
        for nome, tipo in colunas:
            if nome not in existentes:
                db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (tabela, nome, tipo))
    # Preenche ficha_id dos registros antigos (o id vinha no inicio de "alvo").
    # Os gatilhos de imutabilidade sao removidos so durante este preenchimento
    # (ex.: servidor voltou para a 3.1 e subiu de novo) e recriados logo abaixo.
    db.execute("DROP TRIGGER IF EXISTS auditoria_sem_alterar")
    db.execute("DROP TRIGGER IF EXISTS auditoria_sem_apagar")
    for r in db.execute("SELECT id, alvo FROM auditoria WHERE ficha_id = '' AND alvo <> ''").fetchall():
        achou = re.match(r"^([0-9a-f]{32})\b", r["alvo"])
        if achou:
            db.execute("UPDATE auditoria SET ficha_id=? WHERE id=?", (achou.group(1), r["id"]))
    db.executescript("""
    CREATE INDEX IF NOT EXISTS ix_auditoria_ficha ON auditoria(ficha_id, id);
    CREATE INDEX IF NOT EXISTS ix_suspeitos_atualizado ON suspeitos(atualizado_em, id);
    CREATE TRIGGER IF NOT EXISTS auditoria_sem_alterar BEFORE UPDATE ON auditoria
    BEGIN SELECT RAISE(ABORT, 'registro de auditoria e imutavel'); END;
    CREATE TRIGGER IF NOT EXISTS auditoria_sem_apagar BEFORE DELETE ON auditoria
    BEGIN SELECT RAISE(ABORT, 'registro de auditoria e imutavel'); END;
    CREATE TRIGGER IF NOT EXISTS versoes_sem_alterar BEFORE UPDATE ON versoes_ficha
    BEGIN SELECT RAISE(ABORT, 'versao anterior e imutavel'); END;
    CREATE TRIGGER IF NOT EXISTS versoes_sem_apagar BEFORE DELETE ON versoes_ficha
    BEGIN SELECT RAISE(ABORT, 'versao anterior e imutavel'); END;
    CREATE TRIGGER IF NOT EXISTS acessos_so_crescem BEFORE UPDATE ON acessos
    WHEN NEW.pedidos < OLD.pedidos OR NEW.itens < OLD.itens OR NEW.usuario <> OLD.usuario
         OR NEW.hora <> OLD.hora OR NEW.tipo <> OLD.tipo
    BEGIN SELECT RAISE(ABORT, 'contagem de acessos nao pode diminuir'); END;
    CREATE TRIGGER IF NOT EXISTS acessos_sem_apagar BEFORE DELETE ON acessos
    BEGIN SELECT RAISE(ABORT, 'registro de acessos e imutavel'); END;
    """)


def preparar_dados():
    os.umask(0o077)
    os.makedirs(caminho(DIR_FOTOS), exist_ok=True)
    if not os.path.exists(caminho(ARQ_CONFIG)):
        salvar_config(dict(CONFIG_PADRAO))
    db = abrir_db()
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(ESQUEMA)
    migrar(db)
    db.commit()
    db.close()


def auditar(db, usuario, ip, acao, alvo="", ficha_id=None):
    """Grava no registro de auditoria (imutavel: gatilhos do banco impedem alterar/apagar)."""
    if ficha_id is None:
        achou = re.match(r"^([0-9a-f]{32})\b", alvo or "")
        ficha_id = achou.group(1) if achou else ""
    db.execute(
        "INSERT INTO auditoria (ts, usuario, ip, acao, alvo, ficha_id, dispositivo) "
        "VALUES (?,?,?,?,?,?,?)",
        (agora_iso(), usuario, ip, acao, alvo, ficha_id,
         getattr(_contexto, "dispositivo", "") or ""),
    )


def registrar_acesso(db, usuario, ip, tipo, itens=1):
    """Soma um acesso (sincronizacao, listagem, foto) na linha da hora.

    A auditoria imutavel recebe so o primeiro acesso da hora de cada origem e os
    saltos de volume; os totais ficam em "acessos", que so pode crescer."""
    medida, limite = LIMITES_VOLUME[tipo]
    disp = getattr(_contexto, "dispositivo", "") or ""
    agora = agora_iso()
    hora = agora[:13]
    with _trava_acessos:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        total = db.execute("SELECT COALESCE(SUM(pedidos),0) AS pedidos, "
                           "COALESCE(SUM(itens),0) AS itens, COUNT(*) AS origens FROM acessos "
                           "WHERE hora=? AND usuario=? AND tipo=?",
                           (hora, usuario, tipo)).fetchone()
        busca = ("SELECT 1 FROM acessos WHERE hora=? AND usuario=? AND tipo=? AND "
                 "dispositivo=? AND ip=?")
        chave = (hora, usuario, tipo, disp, ip)
        existe = db.execute(busca, chave).fetchone()
        # O nome do aparelho vem do cliente: sem este teto ele inundaria o registro.
        if not existe and total["origens"] >= MAX_ORIGENS_HORA:
            chave = (hora, usuario, tipo, "(várias origens)", "")
            existe = db.execute(busca, chave).fetchone()
        if existe:
            db.execute("UPDATE acessos SET pedidos=pedidos+1, itens=itens+?, ultima_em=? "
                       "WHERE hora=? AND usuario=? AND tipo=? AND dispositivo=? AND ip=?",
                       (itens, agora) + chave)
        else:
            db.execute("INSERT INTO acessos (hora, usuario, tipo, dispositivo, ip, pedidos, itens, "
                       "primeira_em, ultima_em) VALUES (?,?,?,?,?,1,?,?,?)",
                       chave + (itens, agora, agora))
            auditar(db, usuario, ip, tipo, "%d item(ns) no 1º acesso da hora; totais em "
                                           "Volume de acessos" % itens)
        antes = total[medida]
        depois = antes + (itens if medida == "itens" else 1)
        marco, cruzado = limite, 0
        while marco <= depois:
            if marco > antes:
                cruzado = marco
            marco *= 2
        if cruzado:
            auditar(db, usuario, ip, "VOLUME_ANORMAL", "%s: %d %s desde as %sh (limite %d)" % (
                tipo, depois, "fichas" if medida == "itens" else "pedidos", hora[11:], limite))
        db.commit()


class Erro(Exception):
    def __init__(self, status, mensagem, codigo=None):
        super().__init__(mensagem)
        self.status = status
        self.mensagem = mensagem
        self.codigo = codigo


def _chave_ip(ip):
    """IPv6: o cliente controla o /64 inteiro, entao o limite vale para o bloco."""
    try:
        end = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if end.version == 6:
        if end.ipv4_mapped:
            return str(end.ipv4_mapped)
        return str(ipaddress.ip_network(ip.split("%")[0] + "/64", strict=False))
    return ip


def _limite_atingido(db, usuario, ip):
    """Diz se este par usuario+IP (ou o usuario, no teto global) deve esperar."""
    agora = time.time()
    par = db.execute("SELECT COUNT(*) FROM tentativas WHERE usuario=? AND ip=? AND ts>?",
                     (usuario, ip, agora - MINUTOS_BLOQUEIO * 60)).fetchone()[0]
    if par >= TENTATIVAS_ANTES_BLOQUEIO:
        return True
    if ip == "painel-local":  # quem esta no proprio computador nao e travado de fora
        return False
    total = db.execute("SELECT COUNT(*) FROM tentativas WHERE usuario=? AND ts>?",
                       (usuario, agora - MINUTOS_JANELA_USUARIO * 60)).fetchone()[0]
    if total < TETO_FALHAS_USUARIO:
        return False
    # Teto estourado: so passa quem ja entrou com este usuario a partir deste IP.
    return not db.execute("SELECT 1 FROM ips_confiaveis WHERE usuario=? AND ip=? AND em>?",
                          (usuario, ip, agora - DIAS_IP_CONHECIDO * 86400)).fetchone()


def usuario_com_bloqueio(db, usuario):
    agora = time.time()
    if db.execute("SELECT 1 FROM tentativas WHERE usuario=? AND ts>? GROUP BY ip HAVING "
                  "COUNT(*)>=?", (usuario, agora - MINUTOS_BLOQUEIO * 60,
                                  TENTATIVAS_ANTES_BLOQUEIO)).fetchone():
        return True
    return db.execute("SELECT COUNT(*) FROM tentativas WHERE usuario=? AND ts>?",
                      (usuario, agora - MINUTOS_JANELA_USUARIO * 60)
                      ).fetchone()[0] >= TETO_FALHAS_USUARIO


def encerrar_sessoes(db, uid, removido=False):
    """Encerra as sessoes guardando o hash dos tokens, para que o aparelho de um
    usuario desativado/excluido seja reconhecido depois."""
    db.execute("INSERT OR REPLACE INTO tokens_revogados (token_hash, usuario_id, em) "
               "SELECT token_hash, usuario_id, ? FROM sessoes WHERE usuario_id=?",
               (time.time(), uid))
    db.execute("DELETE FROM sessoes WHERE usuario_id=?", (uid,))
    if removido:  # o SQLite pode reaproveitar o id num cadastro futuro
        db.execute("UPDATE tokens_revogados SET usuario_id=NULL WHERE usuario_id=?", (uid,))


def token_revogado(db, token_hash):
    linha = db.execute(
        "SELECT u.ativo FROM (SELECT usuario_id FROM sessoes WHERE token_hash=? UNION ALL "
        "SELECT usuario_id FROM tokens_revogados WHERE token_hash=?) t "
        "LEFT JOIN usuarios u ON u.id = t.usuario_id LIMIT 1", (token_hash, token_hash)).fetchone()
    return linha is not None and not linha["ativo"]


def _ip_bloqueado(ip):
    limite = time.time() - MINUTOS_JANELA_IP * 60
    lista = [t for t in _falhas_ip.get(ip, []) if t > limite]
    if lista:
        _falhas_ip[ip] = lista
    else:
        _falhas_ip.pop(ip, None)
    return len(lista) >= FALHAS_POR_IP


# -- auditoria de falhas ------------------------------------------------------
# Guarda erros do servidor e do aplicativo SEM dados pessoais (CPF, tokens,
# e-mails, IDs e IPs sao mascarados) para o administrador copiar o relatorio
# e enviar ao suporte.

_PADROES_SENSIVEIS = [
    (re.compile(r"Bearer\s+[A-Za-z0-9_\-.]+"), "Bearer ***"),
    (re.compile(r"(?i)(senha|password|token|authorization)(\s*[=:]\s*)\S+"), r"\1\2***"),
    (re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b"), "[CPF]"),
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "[login@endereco]"),
    (re.compile(r"\b[0-9a-fA-F]{32}\b"), "[id]"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "[ip]"),
    (re.compile(r"/home/[^/\s]+"), "/home/[usuario]"),
    (re.compile(r"([?&](q|nome|cpf|rg|placa)=)[^&\s\"']*"), r"\1[removido]"),
]


def limpar_texto(texto, limite=LIMITE_DETALHE_FALHA):
    texto = str(texto or "")
    for padrao, troca in _PADROES_SENSIVEIS:
        texto = padrao.sub(troca, texto)
    texto = "".join(c for c in texto if c == "\n" or c == "\t" or c >= " ")
    if len(texto) > limite:
        texto = texto[:limite // 3] + "\n[... cortado ...]\n" + texto[-(limite * 2 // 3):]
    return texto


def registrar_falha(origem, titulo, detalhe, usuario="", versao="", db=None, codigo=""):
    """Registra uma falha. Nunca levanta excecao (nao pode piorar o problema).

    Cada defeito tem um CODIGO estavel (KP-COMPONENTE-XXXXXX): o app manda o seu; para os
    erros do servidor ele e derivado da assinatura (origem, titulo e fim da pilha).
    """
    try:
        titulo = limpar_texto(titulo, 160).replace("\n", " ").strip() or "(sem titulo)"
        detalhe = limpar_texto(detalhe)
        codigo = str(codigo or "").strip().upper()
        if CODIGO_FALHA.fullmatch(codigo):
            base = origem + "|" + codigo
        else:
            linhas = [l for l in detalhe.splitlines() if l.strip()]
            base = origem + "|" + titulo + "|" + "|".join(linhas[-3:])
            codigo = ""
        assinatura = hashlib.sha1(base.encode("utf-8", "replace")).hexdigest()[:16]
        if not codigo:
            codigo = "KP-%s-%s" % ("SRV" if origem == "servidor" else "APP", assinatura[:6].upper())
        proprio = db is None
        if proprio:
            db = abrir_db()
        aviso = None
        try:
            agora = agora_iso()
            ja = db.execute("SELECT id, ocorrencias FROM falhas WHERE assinatura=? AND resolvida=0",
                            (assinatura,)).fetchone()
            if ja:
                db.execute("UPDATE falhas SET ocorrencias=ocorrencias+1, ultima_em=? WHERE id=?",
                           (agora, ja["id"]))
                if ja["ocorrencias"] + 1 in (10, 100, 1000):
                    aviso = _texto_aviso_falha(codigo, origem, versao, titulo, detalhe,
                                               ja["ocorrencias"] + 1)
            else:
                db.execute(
                    "INSERT INTO falhas (assinatura, origem, titulo, detalhe, usuario, versao, "
                    "primeira_em, ultima_em, codigo) VALUES (?,?,?,?,?,?,?,?,?)",
                    (assinatura, origem, titulo, detalhe, usuario or "", str(versao or "")[:20],
                     agora, agora, codigo))
                db.execute("DELETE FROM falhas WHERE id NOT IN "
                           "(SELECT id FROM falhas ORDER BY id DESC LIMIT ?)",
                           (MAX_FALHAS_GUARDADAS,))
                aviso = _texto_aviso_falha(codigo, origem, versao, titulo, detalhe, 1)
            db.commit()
        finally:
            if proprio:
                db.close()
        if aviso:
            notificar_telegram(aviso)
    except Exception:
        traceback.print_exc()


# -- encaminhamento ao desenvolvedor (Telegram) ---------------------------------
# Desligado ate o administrador informar o token do bot e o chat no painel (Falhas).
# Vai so o que ja esta na tela Falhas: codigo, versao, titulo e pilha, depois da
# limpeza de dados pessoais. Nunca vai o usuario (login) do policial.

_envios_telegram = []
_trava_telegram = threading.Lock()


def _texto_aviso_falha(codigo, origem, versao, titulo, detalhe, vezes):
    cfg = carregar_config()
    cab = ("Keep Policial - falha nova" if vezes == 1
           else "Keep Policial - falha repetiu %d vezes" % vezes)
    texto = "%s\nCodigo: %s\nServidor: %s (versao %s)\nOrigem: %s%s\n\n%s\n\n%s" % (
        cab, codigo, cfg.get("nome_destacamento", ""), VERSAO, origem,
        (" " + str(versao)) if versao else "", titulo, detalhe[:2500])
    return texto[:3900]


def telegram_configurado(cfg=None):
    cfg = cfg or carregar_config()
    return bool(cfg.get("telegram_token")) and bool(cfg.get("telegram_chat"))


def _telegram_api(token, metodo, dados=None):
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/%s" % (token, metodo),
        data=json.dumps(dados or {}).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "KeepPolicial/" + VERSAO})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            resp = json.loads(r.read(1000000).decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            resp = json.loads(e.read(100000).decode("utf-8"))
        except Exception:
            resp = {"description": "HTTP %d" % e.code}
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ValueError("sem conexão com o Telegram (%s)" % getattr(e, "reason", e))
    if not resp.get("ok"):
        raise ValueError(str(resp.get("description") or "resposta inválida")[:200])
    return resp.get("result")


def enviar_telegram(texto, cfg=None):
    """Envia agora (levanta ValueError com o motivo). Texto puro, sem formatacao."""
    cfg = cfg or carregar_config()
    if not telegram_configurado(cfg):
        raise ValueError("Telegram não configurado.")
    _telegram_api(cfg["telegram_token"], "sendMessage",
                  {"chat_id": cfg["telegram_chat"], "text": texto[:4000],
                   "disable_web_page_preview": True})


def notificar_telegram(texto):
    """Envio em segundo plano, com limite por hora. Nunca levanta excecao."""
    try:
        cfg = carregar_config()
        if not telegram_configurado(cfg):
            return
        with _trava_telegram:
            agora = time.time()
            _envios_telegram[:] = [t for t in _envios_telegram if agora - t < 3600]
            if len(_envios_telegram) >= MAX_TELEGRAM_HORA:
                return
            _envios_telegram.append(agora)

        def enviar():
            try:
                enviar_telegram(texto, cfg)
            except Exception as e:
                # Nao registra como falha (evitaria um laco de avisos).
                sys.stderr.write("[%s] Telegram: %s\n" % (agora_iso(), str(e).replace(
                    cfg.get("telegram_token", "-"), "***")))
        threading.Thread(target=enviar, daemon=True).start()
    except Exception:
        traceback.print_exc()


def relatorio_suporte(db):
    """Texto pronto para o administrador copiar e colar no suporte."""
    cfg = carregar_config()
    est = estado_atualizacao()
    abertas = db.execute("SELECT * FROM falhas WHERE resolvida=0 ORDER BY ultima_em DESC "
                         "LIMIT 25").fetchall()
    apps = db.execute("SELECT versao_app, COUNT(*) n FROM dispositivos GROUP BY versao_app "
                      "ORDER BY versao_app").fetchall()
    out = ["=== RELATORIO KEEP POLICIAL ===",
           "Gerado em: " + agora_iso(),
           "Servidor: %s | Python %s | %s" % (VERSAO, sys.version.split()[0], sys.platform),
           "Release mais nova conhecida: %s" % (est.get("ultima_release") or "-"),
           "Endereco pela internet configurado: %s"
           % ("sim" if cfg.get("endereco_publico") else "NAO"),
           "Versoes do app em uso: %s" % (", ".join("%s x%d" % (a["versao_app"], a["n"])
                                                     for a in apps) or "nenhuma ainda"),
           "Falhas em aberto: %d" % len(abertas), ""]
    for f in abertas:
        out += ["--- Falha #%d | %s | origem: %s | versao: %s | %d ocorrencia(s) | "
                "primeira %s | ultima %s ---" % (f["id"], f["codigo"] or "-", f["origem"],
                                                  f["versao"] or "-",
                                                  f["ocorrencias"], f["primeira_em"],
                                                  f["ultima_em"]),
                f["titulo"], f["detalhe"], ""]
    out.append("=== FIM DO RELATORIO ===")
    return "\n".join(out)


def _hash_falso():
    global _HASH_FALSO
    if _HASH_FALSO is None:
        _HASH_FALSO = hash_senha(secrets.token_urlsafe(16))
    return _HASH_FALSO


def conferir_credenciais(db, usuario, senha, ip, acao_falha="LOGIN_FALHOU"):
    """Confere usuario/senha com bloqueio por usuario+IP, teto por usuario e por IP.

    Login inexistente e existente recebem exatamente o mesmo tratamento. A
    tentativa e contada ANTES de verificar a senha: assim tentativas em paralelo
    nao furam o limite. A verificacao (PBKDF2, lenta) e a espera apos erro ficam
    FORA da trava global, para um atacante nao travar o login dos demais."""
    usuario = usuario[:64]
    chave = _chave_ip(ip)
    with _trava_login:
        if _ip_bloqueado(chave):
            raise Erro(429, "Muitas tentativas erradas a partir desta conexão. "
                            "Aguarde %d minutos." % MINUTOS_JANELA_IP)
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM tentativas WHERE ts < ?",
                   (time.time() - MINUTOS_JANELA_USUARIO * 60,))
        if _limite_atingido(db, usuario, chave):
            db.commit()
            raise Erro(429, MSG_MUITAS_TENTATIVAS)
        marca = time.time()
        _falhas_ip.setdefault(chave, []).append(marca)
        db.execute("INSERT INTO tentativas (usuario, ip, ts) VALUES (?,?,?)",
                   (usuario, chave, marca))
        db.commit()
        linha = db.execute("SELECT * FROM usuarios WHERE usuario = ?", (usuario,)).fetchone()
        removido = None if linha else db.execute(
            "SELECT * FROM usuarios_removidos WHERE usuario = ?", (usuario,)).fetchone()
    conta = linha or removido
    if conta:
        correta = conferir_senha(senha, conta["senha_hash"])
    else:
        conferir_senha(senha, _hash_falso())
        correta = False
    if not correta:
        with _trava_login:
            auditar(db, usuario, ip, acao_falha)
            db.commit()
        time.sleep(1)
        raise Erro(401, "Usuário ou senha incorretos.")
    with _trava_login:
        try:
            _falhas_ip.get(chave, []).remove(marca)
        except ValueError:
            pass
        db.execute("DELETE FROM tentativas WHERE usuario=? AND ip=?", (usuario, chave))
        # So depois da senha correta se revela que o acesso foi revogado.
        if removido or not linha["ativo"]:
            auditar(db, usuario, ip, "LOGIN_REVOGADO")
            db.commit()
            raise Erro(401, MSG_REVOGADO, CODIGO_REVOGADO)
        if not _eh_local(ip) and ip != "painel-local":
            db.execute("INSERT OR REPLACE INTO ips_confiaveis (usuario, ip, em) VALUES (?,?,?)",
                       (usuario, chave, time.time()))
        db.commit()
    return linha


# -- operacoes de usuarios (usadas pelo painel e pela linha de comando) -------

def validar_login(login):
    login = (login or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{3,40}", login):
        raise ValueError("Login inválido: use 3 a 40 caracteres (letras minúsculas, "
                         "números, ponto, _ ou -), sem espaços.")
    return login


def validar_senha(senha):
    if len(senha or "") < 8:
        raise ValueError("A senha deve ter no mínimo 8 caracteres.")
    return senha


def _admins_ativos(db, exceto_id=None):
    return db.execute("SELECT COUNT(*) FROM usuarios WHERE papel='admin' AND ativo=1 AND id<>?",
                      (exceto_id or -1,)).fetchone()[0]


def _esquecer_login(db, login):
    """Login (re)utilizado: nao herda nada de quem o usava antes."""
    for tabela in ("usuarios_removidos", "ips_confiaveis", "tentativas"):
        db.execute("DELETE FROM %s WHERE usuario=?" % tabela, (login,))


def op_criar_usuario(db, login, nome, papel, senha, autor, ip="local"):
    login = validar_login(login)
    validar_senha(senha)
    if papel not in ("admin", "usuario"):
        raise ValueError("Papel inválido.")
    if db.execute("SELECT 1 FROM usuarios WHERE usuario = ?", (login,)).fetchone():
        raise ValueError("Já existe um usuário com o login '%s'." % login)
    nome = (nome or "").strip()[:80] or login
    db.execute("INSERT INTO usuarios (usuario, nome, senha_hash, papel, criado_em) "
               "VALUES (?,?,?,?,?)", (login, nome, hash_senha(senha), papel, agora_iso()))
    _esquecer_login(db, login)
    auditar(db, autor, ip, "CRIAR_USUARIO", "%s (%s)" % (login, papel))
    db.commit()
    return login


def op_editar_usuario(db, uid, login, nome, papel, senha, autor, ip="local"):
    """Altera login, nome, papel e (se informada) a senha."""
    u = db.execute("SELECT * FROM usuarios WHERE id = ?", (uid,)).fetchone()
    if not u:
        raise ValueError("Usuário não encontrado.")
    login = validar_login(login)
    if papel not in ("admin", "usuario"):
        raise ValueError("Papel inválido.")
    if login != u["usuario"] and db.execute(
            "SELECT 1 FROM usuarios WHERE usuario = ?", (login,)).fetchone():
        raise ValueError("Já existe um usuário com o login '%s'." % login)
    if u["papel"] == "admin" and papel != "admin" and u["ativo"] and not _admins_ativos(db, uid):
        raise ValueError("É preciso manter ao menos um administrador ativo.")
    nome = (nome or "").strip()[:80] or login
    db.execute("UPDATE usuarios SET usuario=?, nome=?, papel=? WHERE id=?",
               (login, nome, papel, uid))
    if login != u["usuario"]:
        _esquecer_login(db, login)
        auditar(db, autor, ip, "RENOMEAR_USUARIO", "%s -> %s" % (u["usuario"], login))
    if papel != u["papel"]:
        auditar(db, autor, ip, "ALTERAR_PAPEL", "%s: %s" % (login, papel))
    if senha:
        validar_senha(senha)
        db.execute("UPDATE usuarios SET senha_hash=?, falhas=0, bloqueado_ate=0 WHERE id=?",
                   (hash_senha(senha), uid))
        encerrar_sessoes(db, uid)  # as do painel caem em HandlerPainel._sessao
        db.execute("DELETE FROM tentativas WHERE usuario=?", (login,))
        auditar(db, autor, ip, "TROCAR_SENHA", login)
    db.commit()
    return login


def op_definir_ativo(db, uid, ativo, autor, ip="local"):
    u = db.execute("SELECT * FROM usuarios WHERE id = ?", (uid,)).fetchone()
    if not u:
        raise ValueError("Usuário não encontrado.")
    if not ativo and u["papel"] == "admin" and not _admins_ativos(db, uid):
        raise ValueError("É preciso manter ao menos um administrador ativo.")
    db.execute("UPDATE usuarios SET ativo=?, falhas=0, bloqueado_ate=0 WHERE id=?",
               (1 if ativo else 0, uid))
    if not ativo:
        encerrar_sessoes(db, uid)
    db.execute("DELETE FROM tentativas WHERE usuario=?", (u["usuario"],))
    auditar(db, autor, ip, "ATIVAR_USUARIO" if ativo else "DESATIVAR_USUARIO", u["usuario"])
    db.commit()
    return u["usuario"]


def op_remover_usuario(db, uid, autor, ip="local"):
    u = db.execute("SELECT * FROM usuarios WHERE id = ?", (uid,)).fetchone()
    if not u:
        raise ValueError("Usuário não encontrado.")
    if u["papel"] == "admin" and not _admins_ativos(db, uid):
        raise ValueError("É preciso manter ao menos um administrador ativo.")
    encerrar_sessoes(db, uid, removido=True)
    db.execute("INSERT OR REPLACE INTO usuarios_removidos (usuario, senha_hash, removido_em) "
               "VALUES (?,?,?)", (u["usuario"], u["senha_hash"], agora_iso()))
    db.execute("DELETE FROM ips_confiaveis WHERE usuario = ?", (u["usuario"],))
    db.execute("DELETE FROM tentativas WHERE usuario = ?", (u["usuario"],))
    db.execute("DELETE FROM usuarios WHERE id = ?", (uid,))
    auditar(db, autor, ip, "REMOVER_USUARIO", u["usuario"])
    db.commit()
    return u["usuario"]


# -- avisos do administrador (pop-up no app) ---------------------------------

def op_publicar_aviso(db, titulo, mensagem, autor, ip="local"):
    titulo = (titulo or "").strip()
    mensagem = (mensagem or "").replace("\r\n", "\n").strip()
    if not mensagem:
        raise ValueError("Escreva a mensagem do aviso.")
    if len(titulo) > LIMITE_TITULO_AVISO:
        raise ValueError("O título deve ter no máximo %d caracteres." % LIMITE_TITULO_AVISO)
    if len(mensagem) > LIMITE_MENSAGEM_AVISO:
        raise ValueError("A mensagem deve ter no máximo %d caracteres." % LIMITE_MENSAGEM_AVISO)
    titulo = titulo or "Aviso do comando"
    cur = db.execute("INSERT INTO avisos (titulo, mensagem, ativo, criado_por, criado_em) "
                     "VALUES (?,?,1,?,?)", (titulo, mensagem, autor, agora_iso()))
    auditar(db, autor, ip, "PUBLICAR_AVISO", "%d (%s)" % (cur.lastrowid, titulo))
    db.commit()
    return cur.lastrowid


def op_definir_aviso_ativo(db, aid, ativo, autor, ip="local"):
    a = db.execute("SELECT * FROM avisos WHERE id = ?", (aid,)).fetchone()
    if not a:
        raise ValueError("Aviso não encontrado.")
    db.execute("UPDATE avisos SET ativo=? WHERE id=?", (1 if ativo else 0, aid))
    auditar(db, autor, ip, "REATIVAR_AVISO" if ativo else "ENCERRAR_AVISO",
            "%d (%s)" % (aid, a["titulo"]))
    db.commit()
    return a["titulo"]


# -- atualizacao do servidor pelo GitHub --------------------------------------

def versao_tupla(texto):
    """'v3.0' / '3.0.0' -> (3, 0, 0). Sem numeros -> (0,)."""
    nums = [int(n) for n in re.findall(r"\d+", str(texto or ""))[:4]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _dir_atualizacao(*partes):
    return caminho(DIR_ATUALIZACAO, *partes)


def _assinatura_guardada():
    """O script root confere a assinatura de novo: precisa destes dois arquivos."""
    return all(os.path.exists(_dir_atualizacao(n)) for n in (ASSET_SOMAS, ASSET_ASSINATURA))


def _gravar_atualizacao(nome, dados):
    tmp = _dir_atualizacao(nome + ".tmp")
    with open(tmp, "wb") as f:
        f.write(dados)
    os.replace(tmp, _dir_atualizacao(nome))


def atualizador_antigo():
    """Instalacao feita antes de o script root conferir a assinatura."""
    pasta = os.path.dirname(os.path.abspath(__file__))
    return (os.path.exists(os.path.join(pasta, "atualizar-servidor.sh"))
            and not os.path.exists(os.path.join(pasta, "chave-publica-release.pem")))


def estado_atualizacao():
    try:
        with open(_dir_atualizacao(ARQ_ESTADO_ATUALIZACAO), encoding="utf-8") as f:
            est = json.load(f)
    except (FileNotFoundError, ValueError):
        est = {}
    # A versao baixada ja foi instalada (ou e mais antiga): nada pendente.
    if est.get("baixada") and versao_tupla(est.get("baixada")) <= versao_tupla(VERSAO):
        est.pop("baixada", None)
        est.pop("sha256", None)
        for nome in (ASSET_SERVIDOR, ASSET_SOMAS, ASSET_ASSINATURA):
            try:
                os.remove(_dir_atualizacao(nome))
            except FileNotFoundError:
                pass
    try:
        with open(_dir_atualizacao(ARQ_RESULTADO_INSTALACAO), encoding="utf-8") as f:
            est["resultado_instalacao"] = json.load(f)
    except (FileNotFoundError, ValueError):
        pass
    est["pedido_instalacao"] = os.path.exists(_dir_atualizacao(ARQ_PEDIDO_INSTALACAO))
    return est


def _salvar_estado_atualizacao(est):
    os.makedirs(_dir_atualizacao(), exist_ok=True)
    est = {k: v for k, v in est.items() if k not in ("resultado_instalacao", "pedido_instalacao")}
    tmp = _dir_atualizacao(ARQ_ESTADO_ATUALIZACAO + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(est, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _dir_atualizacao(ARQ_ESTADO_ATUALIZACAO))


def _baixar(url, limite, aceitar="application/octet-stream"):
    req = urllib.request.Request(url, headers={"User-Agent": "KeepPolicial-Servidor",
                                               "Accept": aceitar})
    with urllib.request.urlopen(req, timeout=60) as r:
        dados = r.read(limite + 1)
    if len(dados) > limite:
        raise ValueError("arquivo maior que o esperado")
    return dados


def _versao_no_codigo(codigo):
    achou = re.search(r'^VERSAO\s*=\s*"([0-9.]+)"', codigo, re.M)
    return achou.group(1) if achou else ""


def conferir_assinatura(somas, assinatura):
    """Confere SHA256SUMS contra a assinatura ECDSA (usa o openssl do Ubuntu)."""
    with tempfile.TemporaryDirectory() as tmp:
        for nome, dados in (("chave.pem", CHAVE_PUBLICA_RELEASE.encode()),
                            ("somas", somas), ("assinatura", assinatura)):
            with open(os.path.join(tmp, nome), "wb") as f:
                f.write(dados)
        try:
            r = subprocess.run(["openssl", "dgst", "-sha256", "-verify",
                                os.path.join(tmp, "chave.pem"), "-signature",
                                os.path.join(tmp, "assinatura"), os.path.join(tmp, "somas")],
                               capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as e:
            raise ValueError("não foi possível conferir a assinatura (openssl): %s" % e)
        if r.returncode != 0 or b"Verified OK" not in r.stdout:
            raise ValueError("assinatura da release inválida: atualização recusada")


_trava_atualizacao = threading.Lock()


def verificar_atualizacao(forcar=False):
    """Consulta a ultima Release no GitHub (uma vez por dia, ou quando forcado) e,
    havendo versao nova do servidor, baixa e confere o arquivo. A instalacao so
    acontece depois que o administrador pedir (painel ou linha de comando)."""
    with _trava_atualizacao:
        est = estado_atualizacao()
        hoje = date.today().isoformat()
        if not forcar and est.get("ultima_verificacao") == hoje:
            return est
        est["ultima_verificacao_em"] = agora_iso()
        try:
            rel = json.loads(_baixar(URL_RELEASE, 1024 * 1024, "application/vnd.github+json"))
            tag = str(rel.get("tag_name") or "")
            est.update(ultima_release=tag, notas=str(rel.get("body") or "")[:3000],
                       pagina_release=str(rel.get("html_url") or ""), erro="")
            assets = {a.get("name"): a.get("browser_download_url")
                      for a in rel.get("assets") or [] if isinstance(a, dict)}
            if versao_tupla(tag) > versao_tupla(VERSAO) and assets.get(ASSET_SERVIDOR) \
                    and (versao_tupla(est.get("baixada")) < versao_tupla(tag)
                         or not _assinatura_guardada()):
                dados = _baixar(assets[ASSET_SERVIDOR], MAX_BYTES_ATUALIZACAO)
                sha = hashlib.sha256(dados).hexdigest()
                if not assets.get(ASSET_SOMAS) or not assets.get(ASSET_ASSINATURA):
                    raise ValueError("a release não tem SHA256SUMS assinado: atualização recusada")
                somas_bin = _baixar(assets[ASSET_SOMAS], 64 * 1024)
                assinatura = _baixar(assets[ASSET_ASSINATURA], 4096)
                conferir_assinatura(somas_bin, assinatura)
                somas = somas_bin.decode("utf-8", "replace")
                esperado = re.search(r"^([0-9a-fA-F]{64})\s+\*?%s\s*$"
                                     % re.escape(ASSET_SERVIDOR), somas, re.M)
                if not esperado or esperado.group(1).lower() != sha:
                    raise ValueError("o SHA-256 do arquivo baixado não confere com o "
                                     "SHA256SUMS da release")
                codigo = dados.decode("utf-8")
                compile(codigo, ASSET_SERVIDOR, "exec")  # so confere a sintaxe; nao executa
                nova = _versao_no_codigo(codigo)
                if "def cmd_servir" not in codigo or not nova:
                    raise ValueError("o arquivo baixado não parece ser o servidor Keep Policial")
                if versao_tupla(nova) > versao_tupla(VERSAO):
                    os.makedirs(_dir_atualizacao(), exist_ok=True)
                    _gravar_atualizacao(ASSET_SOMAS, somas_bin)
                    _gravar_atualizacao(ASSET_ASSINATURA, assinatura)
                    _gravar_atualizacao(ASSET_SERVIDOR, dados)
                    est.update(baixada=nova, sha256=sha, baixada_em=agora_iso())
                    print("Atualização %s do servidor baixada. Aguardando o administrador "
                          "autorizar a instalação (painel > Atualizações)." % nova)
            est["ultima_verificacao"] = hoje
        except (OSError, ValueError, UnicodeDecodeError, SyntaxError, urllib.error.URLError) as e:
            # Sem internet ou GitHub fora: tenta de novo mais tarde (nao marca o dia).
            est["erro"] = str(e)[:300]
        _salvar_estado_atualizacao(est)
        return estado_atualizacao()


def op_pedir_instalacao(db, autor, ip="local"):
    est = estado_atualizacao()
    arq = _dir_atualizacao(ASSET_SERVIDOR)
    if not est.get("baixada") or not os.path.exists(arq):
        raise ValueError("Não há atualização baixada para instalar.")
    with open(arq, "rb") as f:
        if hashlib.sha256(f.read()).hexdigest() != est.get("sha256"):
            raise ValueError("O arquivo baixado foi alterado. Clique em 'Verificar agora' "
                             "para baixar de novo.")
    if not _assinatura_guardada():
        raise ValueError("Falta a assinatura do arquivo baixado. Clique em 'Verificar agora' "
                         "para baixar de novo.")
    try:
        os.remove(_dir_atualizacao(ARQ_RESULTADO_INSTALACAO))
    except FileNotFoundError:
        pass
    # Gravado de uma vez: o script root nunca le um pedido pela metade.
    _gravar_atualizacao(ARQ_PEDIDO_INSTALACAO, json.dumps(
        {"versao": est["baixada"], "sha256": est["sha256"], "autor": autor,
         "em": agora_iso()}).encode("utf-8"))
    auditar(db, autor, ip, "PEDIR_ATUALIZACAO_SERVIDOR", "%s -> %s" % (VERSAO, est["baixada"]))
    db.commit()
    return est["baixada"]


def iniciar_verificador_diario():
    """Verifica ao iniciar o servidor e, depois, na primeira hora de cada novo dia."""
    def laco():
        while True:
            try:
                verificar_atualizacao()
            except Exception:
                registrar_falha("atualizacao", "Falha no verificador de atualizacao",
                                traceback.format_exc(), "", VERSAO)
            time.sleep(1800)
    threading.Thread(target=laco, daemon=True, name="atualizacao").start()


# ---------------------------------------------------------------------------
# API HTTPS
# ---------------------------------------------------------------------------

ID = r"([0-9a-f]{32})"
ROTAS = [
    ("GET", r"^/api/info$", "info", False),
    ("POST", r"^/api/login$", "login", False),
    ("POST", r"^/api/logout$", "logout", True),
    ("GET", r"^/api/eu$", "eu", True),
    ("GET", r"^/api/suspeitos$", "listar", True),
    ("POST", r"^/api/suspeitos$", "criar", True),
    ("GET", r"^/api/suspeitos/" + ID + r"$", "obter", True),
    ("PUT", r"^/api/suspeitos/" + ID + r"$", "atualizar", True),
    ("DELETE", r"^/api/suspeitos/" + ID + r"$", "excluir", True),
    ("POST", r"^/api/suspeitos/" + ID + r"/fotos$", "enviar_foto", True),
    ("GET", r"^/api/fotos/" + ID + r"$", "obter_foto", True),
    ("DELETE", r"^/api/fotos/" + ID + r"$", "excluir_foto", True),
    ("GET", r"^/api/avisos$", "avisos", True),
    ("POST", r"^/api/avisos/(\d{1,9})/ciente$", "aviso_ciente", True),
    ("POST", r"^/api/falhas$", "relatar_falha", True),
    ("GET", r"^/api/sync$", "sincronizar", True),
    ("POST", r"^/api/consultas$", "registrar_consultas", True),
    ("GET", r"^/api/suspeitos/" + ID + r"/historico$", "historico", True),
]


class Handler(BaseHTTPRequestHandler):
    server_version = "KeepPolicial/" + VERSAO
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, formato, *args):
        # A linha da requisicao pode ter o termo buscado (nome, CPF, placa):
        # o log guarda so o caminho, sem a parte depois do "?".
        linha = re.sub(r"\?\S*", "", limpar_texto(formato % args, 300))
        sys.stderr.write("[%s] %s %s\n" % (agora_iso(), self.client_address[0], linha))

    # -- infraestrutura ----------------------------------------------------

    def do_GET(self):
        self._tratar("GET")

    def do_POST(self):
        self._tratar("POST")

    def do_PUT(self):
        self._tratar("PUT")

    def do_DELETE(self):
        self._tratar("DELETE")

    @property
    def ip(self):
        return self.client_address[0]

    def _descartar_corpo(self):
        # Le o corpo nao consumido antes de responder com erro; se a conexao
        # fechasse com dados pendentes, o TCP descartaria a resposta (RST).
        if self._corpo_lido:
            return
        self._corpo_lido = True
        try:
            restante = min(int(self.headers.get("Content-Length", "0")), 2 * MAX_BYTES_FOTO)
            while restante > 0:
                bloco = self.rfile.read(min(65536, restante))
                if not bloco:
                    break
                restante -= len(bloco)
        except (ValueError, OSError):
            pass

    def _tratar(self, metodo):
        self._corpo_lido = False
        # Origem do pedido para a auditoria (modelo do celular informado pelo app).
        disp = re.sub(r"[^\w .:()/+-]", "", self.headers.get("X-Keep-Dispositivo", ""))[:60]
        _contexto.dispositivo = disp.strip()
        try:
            url = urlparse(self.path)
            for m, padrao, nome, exige_login in ROTAS:
                if m != metodo:
                    continue
                achou = re.match(padrao, url.path)
                if not achou:
                    continue
                db = abrir_db()
                try:
                    usuario = self._autenticar(db) if exige_login else None
                    getattr(self, "r_" + nome)(db, usuario, parse_qs(url.query), *achou.groups())
                finally:
                    db.close()
                return
            raise Erro(404, "Rota não encontrada.")
        except Erro as e:
            self._descartar_corpo()
            self.close_connection = True
            resposta = {"erro": e.mensagem}
            if e.codigo:
                resposta["codigo"] = e.codigo
            self._json(e.status, resposta)
        except Exception:
            detalhe = traceback.format_exc()
            sys.stderr.write(limpar_texto(detalhe) + "\n")
            registrar_falha("servidor", "Erro interno em %s %s" % (
                metodo, urlparse(self.path).path), detalhe,
                getattr(self, "_usuario_atual", ""), VERSAO)
            self._descartar_corpo()
            self.close_connection = True
            self._json(500, {"erro": "Erro interno no servidor."})

    def _cabecalhos_comuns(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            self.send_header("Connection", "close")

    def _json(self, status, obj):
        corpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self._cabecalhos_comuns()
        self.end_headers()
        self.wfile.write(corpo)

    def _ler_corpo(self, limite):
        try:
            tamanho = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise Erro(400, "Content-Length inválido.")
        if tamanho > limite:
            raise Erro(413, "Conteúdo grande demais.")
        self._corpo_lido = True
        return self.rfile.read(tamanho) if tamanho > 0 else b""

    def _ler_json(self):
        bruto = self._ler_corpo(MAX_BYTES_JSON)
        try:
            dados = json.loads(bruto.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            raise Erro(400, "JSON inválido.")
        if not isinstance(dados, dict):
            raise Erro(400, "JSON inválido.")
        return dados

    def _autenticar(self, db):
        cab = self.headers.get("Authorization", "")
        if not cab.startswith("Bearer "):
            raise Erro(401, "Faça login.")
        marca = hash_token(cab[7:].strip())
        linha = db.execute(
            "SELECT u.* FROM sessoes s JOIN usuarios u ON u.id = s.usuario_id "
            "WHERE s.token_hash = ? AND s.expira > ? AND u.ativo = 1",
            (marca, time.time()),
        ).fetchone()
        if not linha:
            if token_revogado(db, marca):
                raise Erro(401, MSG_REVOGADO, CODIGO_REVOGADO)
            raise Erro(401, "Sessão expirada. Faça login novamente.")
        self._usuario_atual = linha["usuario"]
        versao = self.headers.get("X-Keep-Versao", "").strip()
        if re.fullmatch(r"\d{1,3}(\.\d{1,3}){0,3}", versao):
            atual = db.execute("SELECT versao_app FROM dispositivos WHERE usuario=?",
                               (linha["usuario"],)).fetchone()
            if not atual or atual["versao_app"] != versao:
                db.execute("INSERT INTO dispositivos (usuario, versao_app, ultima_em) "
                           "VALUES (?,?,?) ON CONFLICT(usuario) DO UPDATE SET "
                           "versao_app=excluded.versao_app, ultima_em=excluded.ultima_em",
                           (linha["usuario"], versao, agora_iso()))
                db.commit()
        return linha

    # -- rotas -------------------------------------------------------------

    def r_info(self, db, u, q):
        cfg = carregar_config()
        self._json(200, {"app": "keeppolicial", "versao": VERSAO,
                         "destacamento": cfg["nome_destacamento"],
                         "endereco_publico": cfg.get("endereco_publico") or ""})

    def r_login(self, db, u, q):
        dados = self._ler_json()
        usuario = str(dados.get("usuario", "")).strip().lower()
        senha = str(dados.get("senha", ""))
        if dados.get("aceite_termo") is not True:
            raise Erro(403, "É obrigatório aceitar o Termo de Compromisso de Sigilo.")
        linha = conferir_credenciais(db, usuario, senha, self.ip)
        cfg = carregar_config()
        token = secrets.token_urlsafe(32)
        expira = time.time() + float(cfg["horas_sessao"]) * 3600
        db.execute("DELETE FROM sessoes WHERE expira < ?",
                   (time.time() - DIAS_SESSAO_VENCIDA * 86400,))
        db.execute("DELETE FROM tokens_revogados WHERE em < ?",
                   (time.time() - DIAS_TOKEN_REVOGADO * 86400,))
        # Condicional: a conta pode ter mudado enquanto a senha era verificada.
        criada = db.execute(
            "INSERT INTO sessoes (token_hash, usuario_id, expira, ip) SELECT ?,?,?,? WHERE "
            "EXISTS (SELECT 1 FROM usuarios WHERE id=? AND senha_hash=? AND ativo=1)",
            (hash_token(token), linha["id"], expira, self.ip, linha["id"], linha["senha_hash"]))
        if not criada.rowcount:
            db.rollback()
            atual = db.execute("SELECT ativo FROM usuarios WHERE id=?", (linha["id"],)).fetchone()
            if not atual or not atual["ativo"]:
                raise Erro(401, MSG_REVOGADO, CODIGO_REVOGADO)
            raise Erro(401, "Usuário ou senha incorretos.")
        db.execute("UPDATE usuarios SET termo_aceito_em=? WHERE id=?", (agora_iso(), linha["id"]))
        auditar(db, usuario, self.ip, "ACEITE_TERMO_SIGILO")
        auditar(db, usuario, self.ip, "LOGIN")
        db.commit()
        self._json(200, {
            "token": token,
            "expira_em": int(expira),
            "usuario": linha["usuario"],
            "nome": linha["nome"],
            "papel": linha["papel"],
            "destacamento": cfg["nome_destacamento"],
            "endereco_publico": cfg.get("endereco_publico") or "",
        })

    def r_logout(self, db, u, q):
        cab = self.headers.get("Authorization", "")
        db.execute("DELETE FROM sessoes WHERE token_hash = ?", (hash_token(cab[7:].strip()),))
        auditar(db, u["usuario"], self.ip, "LOGOUT")
        db.commit()
        self._json(200, {"ok": True})

    def r_eu(self, db, u, q):
        self._json(200, {"usuario": u["usuario"], "nome": u["nome"], "papel": u["papel"]})

    def r_avisos(self, db, u, q):
        """Avisos ativos que este policial ainda nao marcou como 'ciente'."""
        itens = [dict(r) for r in db.execute(
            "SELECT a.id, a.titulo, a.mensagem, a.criado_por, a.criado_em FROM avisos a "
            "WHERE a.ativo = 1 AND NOT EXISTS (SELECT 1 FROM avisos_ciencia c "
            "WHERE c.aviso_id = a.id AND c.usuario = ?) ORDER BY a.id", (u["usuario"],))]
        self._json(200, {"avisos": itens})

    def r_aviso_ciente(self, db, u, q, aid):
        a = db.execute("SELECT titulo FROM avisos WHERE id = ?", (int(aid),)).fetchone()
        if not a:
            raise Erro(404, "Aviso não encontrado.")
        cur = db.execute("INSERT OR IGNORE INTO avisos_ciencia (aviso_id, usuario, em) "
                         "VALUES (?,?,?)", (int(aid), u["usuario"], agora_iso()))
        if cur.rowcount:
            auditar(db, u["usuario"], self.ip, "CIENTE_AVISO", "%s (%s)" % (aid, a["titulo"]))
        db.commit()
        self._json(200, {"ok": True})

    def r_relatar_falha(self, db, u, q):
        """O app envia aqui erros inesperados (sem dados de fichas)."""
        dados = self._ler_json()
        desde = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 3600))
        recentes = db.execute("SELECT COUNT(*) FROM falhas WHERE origem='app' AND usuario=? "
                              "AND ultima_em > ?", (u["usuario"], desde)).fetchone()[0]
        if recentes >= MAX_RELATOS_APP_HORA:
            raise Erro(429, "Limite de relatos por hora atingido.")
        titulo = str(dados.get("titulo", ""))[:200]
        detalhe = "Android: %s\n%s" % (str(dados.get("android", ""))[:60],
                                       str(dados.get("detalhe", ""))[:LIMITE_DETALHE_FALHA * 2])
        registrar_falha("app", titulo, detalhe, u["usuario"],
                        str(dados.get("versao_app", ""))[:20], db,
                        codigo=str(dados.get("codigo", ""))[:20])
        self._json(201, {"ok": True})

    def r_sincronizar(self, db, u, q):
        """Fichas alteradas desde o ultimo ponto (para o app guardar copia local).

        apos=<atualizado_em>|<id> pagina por chave; excl=<n> e o ultimo registro de
        exclusao ja recebido. Quando nao ha mais paginas, o cursor volta 5 s no
        tempo: alteracoes do mesmo segundo nao se perdem (reenvio e inofensivo)."""
        apos = (q.get("apos") or [""])[0]
        ts, _, ultimo_id = apos.partition("|")
        if ts and not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", ts):
            raise Erro(400, "Cursor inválido.")
        try:
            excl = int((q.get("excl") or ["0"])[0])
        except ValueError:
            raise Erro(400, "Cursor inválido.")
        linhas = db.execute(
            "SELECT id, atualizado_em FROM suspeitos WHERE atualizado_em > ? OR "
            "(atualizado_em = ? AND id > ?) ORDER BY atualizado_em, id LIMIT ?",
            (ts, ts, ultimo_id, LIMITE_SYNC + 1)).fetchall()
        mais = len(linhas) > LIMITE_SYNC
        linhas = linhas[:LIMITE_SYNC]
        fichas = [self._ficha_completa(db, r["id"]) for r in linhas]
        excluidas = db.execute(
            "SELECT id, ficha_id FROM auditoria WHERE acao='EXCLUIR_FICHA' AND id > ? "
            "ORDER BY id LIMIT 500", (excl,)).fetchall()
        novo_excl = excluidas[-1]["id"] if excluidas else excl
        mais_exclusoes = len(excluidas) >= 500
        if mais:
            cursor = "%s|%s" % (linhas[-1]["atualizado_em"], linhas[-1]["id"])
        else:
            recuo = datetime.now().timestamp() - 5
            cursor = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(recuo)) + "|"
        if fichas:
            registrar_acesso(db, u["usuario"], self.ip, "SINCRONIZAR", len(fichas))
        if fichas and not ts:
            registrar_acesso(db, u["usuario"], self.ip, "SINCRONIZAR_COMPLETA", len(fichas))
        self._json(200, {"fichas": fichas, "excluidas": [r["ficha_id"] for r in excluidas],
                         "cursor": cursor, "excl": novo_excl, "mais": mais or mais_exclusoes,
                         "agora": agora_iso()})

    def r_registrar_consultas(self, db, u, q):
        """Consultas feitas no aparelho (inclusive offline): entram na auditoria."""
        itens = self._ler_json().get("itens")
        if not isinstance(itens, list) or len(itens) > MAX_CONSULTAS_LOTE:
            raise Erro(400, "Lista de consultas inválida.")
        gravadas = 0
        for it in itens:
            if not isinstance(it, dict):
                continue
            fid = str(it.get("id", ""))
            quando = re.sub(r"[^0-9 :\-]", "", str(it.get("em", "")))[:19]
            ficha = db.execute("SELECT nome FROM suspeitos WHERE id = ?", (fid,)).fetchone() \
                if re.fullmatch(r"[0-9a-f]{32}", fid) else None
            if not ficha:
                continue
            auditar(db, u["usuario"], self.ip, "VER_FICHA",
                    "%s (%s) | consulta no aparelho em %s" % (fid, ficha["nome"], quando or "?"))
            gravadas += 1
        db.commit()
        self._json(200, {"gravadas": gravadas})

    def r_historico(self, db, u, q, sid):
        """Registro de auditoria da ficha: quem, o que, quando e de onde."""
        if not db.execute("SELECT 1 FROM suspeitos WHERE id = ?", (sid,)).fetchone():
            raise Erro(404, "Ficha não encontrada.")
        itens = [dict(r) for r in db.execute(
            "SELECT a.ts, a.usuario, COALESCE(NULLIF(u.nome,''), a.usuario) AS nome, a.acao, "
            "a.alvo, a.ip, a.dispositivo FROM auditoria a LEFT JOIN usuarios u "
            "ON u.usuario = a.usuario WHERE a.ficha_id = ? ORDER BY a.id DESC LIMIT ?",
            (sid, LIMITE_HISTORICO))]
        if u["papel"] != "admin":  # origem das consultas dos colegas: so o administrador
            for item in itens:
                if item["usuario"] != u["usuario"]:
                    item["ip"] = item["dispositivo"] = ""
        self._json(200, {"historico": itens})

    def r_listar(self, db, u, q):
        fichas = Handler._buscar_fichas(db, (q.get("q") or [""])[0])
        registrar_acesso(db, u["usuario"], self.ip, "LISTAR_FICHAS", len(fichas))
        self._json(200, {"suspeitos": fichas})

    @staticmethod
    def _buscar_fichas(db, texto):
        """Lista resumida das fichas (busca do app e do painel)."""
        termo = normalizar(texto or "").strip()
        sql = ("SELECT s.id, s.nome, s.alcunha, s.cpf, s.comportamento, s.atualizado_em, "
               "s.cnh_categoria, s.cnh_validade, s.status, "
               "(SELECT f.id FROM fotos f WHERE f.suspeito_id = s.id ORDER BY f.ordem LIMIT 1) "
               "AS foto_capa, "
               "(SELECT COUNT(*) FROM passagens p WHERE p.suspeito_id = s.id) AS qtd_passagens "
               "FROM suspeitos s")
        args = []
        if termo:
            partes = termo.split()
            # Cada termo vale como digitado ou sem pontuação (placa ABC-1D23 = ABC1D23).
            sql += " WHERE " + " AND ".join(["(s.busca LIKE ? OR s.busca LIKE ?)"] * len(partes))
            for p in partes:
                p = p.replace("%", "").replace("_", "")
                args += ["%" + p + "%", "%" + (re.sub(r"[^0-9a-z]", "", p) or p) + "%"]
        sql += " ORDER BY s.atualizado_em DESC"
        return [dict(r) for r in db.execute(sql, args).fetchall()]

    @staticmethod
    def _validar_ficha(dados):
        ficha = {}
        for campo, limite in LIMITES.items():
            valor = str(dados.get(campo, "") or "").strip()
            if len(valor) > limite:
                raise Erro(400, "Campo '%s' excede %d caracteres." % (campo, limite))
            ficha[campo] = valor
        comp = str(dados.get("comportamento", "") or "")
        if comp not in COMPORTAMENTOS:
            raise Erro(400, "Comportamento inválido.")
        ficha["comportamento"] = comp
        # Campos da 3.2: se a chave nao vier (apps antigos), o valor gravado e mantido.
        if "cnh_numero" in dados:
            numero = somente_digitos(str(dados.get("cnh_numero") or ""))
            if len(numero) > 11:
                raise Erro(400, "O nº da CNH tem no máximo 11 dígitos.")
            ficha["cnh_numero"] = numero
        if "cnh_categoria" in dados:
            cat = str(dados.get("cnh_categoria") or "").strip().upper()
            if cat not in CNH_CATEGORIAS:
                raise Erro(400, "Categoria de CNH inválida.")
            ficha["cnh_categoria"] = cat
        if "cnh_validade" in dados:
            ficha["cnh_validade"] = Handler._data_iso(dados.get("cnh_validade"))
        if "nascimento" in dados:
            ficha["nascimento"] = Handler._data_iso(dados.get("nascimento"))
        if "status" in dados:
            st = str(dados.get("status") or "").strip().upper()
            if st not in STATUS_OPERACIONAL:
                raise Erro(400, "Status operacional inválido.")
            ficha["status"] = st
        passagens = dados.get("passagens") or []
        if not isinstance(passagens, list) or len(passagens) > MAX_PASSAGENS:
            raise Erro(400, "Lista de passagens inválida.")
        lista = []
        for p in passagens:
            if not isinstance(p, dict):
                raise Erro(400, "Passagem inválida.")
            reds = str(p.get("reds", "") or "").strip()
            descr = str(p.get("descricao", "") or "").strip()
            data = str(p.get("data", "") or "").strip()[:10]
            if len(reds) > LIMITE_REDS or len(descr) > LIMITE_DESCR_PASSAGEM:
                raise Erro(400, "Passagem com texto longo demais.")
            if reds or descr:
                lista.append((reds, descr, data))
        # App 1.0 nao conhece veiculos: sem a chave, os veiculos gravados sao mantidos.
        veiculos = (dados.get("veiculos") or []) if "veiculos" in dados else None
        if veiculos is not None and (not isinstance(veiculos, list) or len(veiculos) > MAX_VEICULOS):
            raise Erro(400, "Lista de veículos inválida (máximo %d)." % MAX_VEICULOS)
        lista_v = None if veiculos is None else []
        for v in veiculos or []:
            if not isinstance(v, dict):
                raise Erro(400, "Veículo inválido.")
            item = {c: str(v.get(c, "") or "").strip() for c in LIMITES_VEICULO}
            item["placa"] = re.sub(r"[^A-Za-z0-9]", "", item["placa"]).upper()
            for c, lim in LIMITES_VEICULO.items():
                if len(item[c]) > lim:
                    raise Erro(400, "Veículo: campo '%s' excede %d caracteres." % (c, lim))
            if any(item.values()):
                lista_v.append(item)
        if not (ficha["nome"] or ficha["alcunha"]):
            raise Erro(400, "Informe ao menos o nome ou a alcunha.")
        ficha["busca"] = ""  # calculado em _gravar_passagens, depois de gravar os veiculos
        return ficha, (lista, lista_v)

    @staticmethod
    def _data_iso(valor):
        """Aceita AAAA-MM-DD ou DD/MM/AAAA e devolve AAAA-MM-DD ('' se vazio)."""
        texto = str(valor or "").strip()
        if not texto:
            return ""
        for formato in ("%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(texto, formato).strftime("%Y-%m-%d")
            except ValueError:
                pass
        raise Erro(400, "Data inválida: use dia/mês/ano.")

    @staticmethod
    def _gravar_passagens(db, sid, listas, ficha):
        lista, lista_v = listas
        db.execute("DELETE FROM passagens WHERE suspeito_id = ?", (sid,))
        for i, (reds, descr, data) in enumerate(lista):
            db.execute("INSERT INTO passagens (suspeito_id, ordem, reds, descricao, data) "
                       "VALUES (?,?,?,?,?)", (sid, i, reds, descr, data))
        if lista_v is not None:
            db.execute("DELETE FROM veiculos WHERE suspeito_id = ?", (sid,))
            for i, v in enumerate(lista_v):
                db.execute("INSERT INTO veiculos (suspeito_id, ordem, marca, modelo, cor, placa) "
                           "VALUES (?,?,?,?,?,?)",
                           (sid, i, v["marca"], v["modelo"], v["cor"], v["placa"]))
        veic = db.execute("SELECT placa, modelo FROM veiculos WHERE suspeito_id = ?", (sid,)).fetchall()
        cnh = db.execute("SELECT cnh_numero FROM suspeitos WHERE id = ?", (sid,)).fetchone()[0]
        busca = " ".join([
            normalizar(ficha["nome"]), normalizar(ficha["alcunha"]),
            somente_digitos(ficha["cpf"]), somente_digitos(ficha["rg"]), normalizar(ficha["rg"]),
            normalizar(ficha["mae"]), " ".join(normalizar(r) for r, _, _ in lista),
            " ".join(normalizar(v["placa"] + " " + v["modelo"]) for v in veic),
            somente_digitos(cnh),
        ])
        db.execute("UPDATE suspeitos SET busca = ? WHERE id = ?", (busca, sid))

    @staticmethod
    def _ficha_completa(db, sid):
        s = db.execute("SELECT * FROM suspeitos WHERE id = ?", (sid,)).fetchone()
        if not s:
            raise Erro(404, "Ficha não encontrada.")
        ficha = dict(s)
        ficha.pop("busca", None)
        ficha["passagens"] = [dict(r) for r in db.execute(
            "SELECT reds, descricao, data FROM passagens WHERE suspeito_id = ? ORDER BY ordem",
            (sid,))]
        ficha["veiculos"] = [dict(r) for r in db.execute(
            "SELECT marca, modelo, cor, placa FROM veiculos WHERE suspeito_id = ? ORDER BY ordem",
            (sid,))]
        ficha["fotos"] = [r["id"] for r in db.execute(
            "SELECT id FROM fotos WHERE suspeito_id = ? ORDER BY ordem", (sid,))]
        return ficha

    def r_criar(self, db, u, q):
        dados = self._ler_json()
        ficha, lista = self._validar_ficha(dados)
        # O app pode criar a ficha offline e informar o id: o reenvio apos uma
        # falha de rede nao duplica (mesmo id + mesmo autor = devolve a existente).
        sid = str(dados.get("id") or "")
        if sid:
            if not re.fullmatch(r"[0-9a-f]{32}", sid):
                raise Erro(400, "Identificador inválido.")
            existe = db.execute("SELECT criado_por FROM suspeitos WHERE id = ?", (sid,)).fetchone()
            if existe:
                if existe["criado_por"] != u["usuario"]:
                    raise Erro(409, "Identificador já utilizado.")
                return self._json(200, self._ficha_completa(db, sid))
        else:
            sid = uuid.uuid4().hex
        agora = agora_iso()
        db.execute(
            "INSERT INTO suspeitos (id, nome, alcunha, cpf, rg, endereco, pai, mae, "
            "comportamento, observacoes, busca, cnh_numero, cnh_categoria, cnh_validade, status, "
            "nascimento, criado_por, criado_em, atualizado_por, atualizado_em) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, ficha["nome"], ficha["alcunha"], ficha["cpf"], ficha["rg"], ficha["endereco"],
             ficha["pai"], ficha["mae"], ficha["comportamento"], ficha["observacoes"],
             ficha["busca"], ficha.get("cnh_numero", ""), ficha.get("cnh_categoria", ""),
             ficha.get("cnh_validade", ""), ficha.get("status", ""), ficha.get("nascimento", ""),
             u["usuario"], agora, u["usuario"], agora))
        self._gravar_passagens(db, sid, lista, ficha)
        auditar(db, u["usuario"], self.ip, "CRIAR_FICHA", "%s (%s)" % (sid, ficha["nome"]))
        db.commit()
        self._json(201, self._ficha_completa(db, sid))

    def r_obter(self, db, u, q, sid):
        ficha = self._ficha_completa(db, sid)
        auditar(db, u["usuario"], self.ip, "VER_FICHA", "%s (%s)" % (sid, ficha["nome"]))
        db.commit()
        self._json(200, ficha)

    @staticmethod
    def _diferencas(antigo, ficha, lista, lista_v):
        """Resumo do que mudou, para o registro de auditoria (campo: 'antes' -> 'depois')."""
        partes = []
        for campo in ("nome", "alcunha", "cpf", "rg", "endereco", "pai", "mae", "comportamento",
                      "observacoes", "cnh_numero", "cnh_categoria", "cnh_validade", "status",
                      "nascimento"):
            if ficha.get(campo) is None:
                continue
            a, n = str(antigo.get(campo) or ""), str(ficha[campo] or "")
            if a != n:
                partes.append("%s: '%s' -> '%s'" % (campo, a[:40], n[:40]))
        antes = [(p["reds"], p["descricao"], p["data"]) for p in antigo["passagens"]]
        if antes != list(lista):
            partes.append("passagens: %d -> %d" % (len(antes), len(lista)))
        if lista_v is not None:
            av = [(v["marca"], v["modelo"], v["cor"], v["placa"]) for v in antigo["veiculos"]]
            nv = [(v["marca"], v["modelo"], v["cor"], v["placa"]) for v in lista_v]
            if av != nv:
                partes.append("veiculos: %d -> %d" % (len(av), len(nv)))
        return "; ".join(partes) or "sem mudança de campos"

    def r_atualizar(self, db, u, q, sid):
        if not db.execute("SELECT 1 FROM suspeitos WHERE id = ?", (sid,)).fetchone():
            raise Erro(404, "Ficha não encontrada.")
        resposta = Handler._aplicar_edicao(db, sid, self._ler_json(), u["usuario"], self.ip)
        self._json(200, resposta)

    @staticmethod
    def _aplicar_edicao(db, sid, dados, autor, ip):
        """Grava a edicao de uma ficha (app ou painel) e registra o que mudou na auditoria."""
        ficha, lista = Handler._validar_ficha(dados)
        # Trava de escrita antes de ler: duas edicoes simultaneas nao perdem versao.
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        antigo = Handler._ficha_completa(db, sid)
        # Edicao feita offline sobre uma versao que mudou no servidor: vale a mais
        # recente (a ultima a chegar), mas o conflito e registrado e nada se perde,
        # pois a versao anterior completa fica em versoes_ficha.
        base = str(dados.get("base_atualizado_em") or "")
        conflito = bool(base) and base != antigo["atualizado_em"]
        db.execute(
            "UPDATE suspeitos SET nome=?, alcunha=?, cpf=?, rg=?, endereco=?, pai=?, mae=?, "
            "comportamento=?, observacoes=?, busca=?, "
            "cnh_numero=COALESCE(?, cnh_numero), cnh_categoria=COALESCE(?, cnh_categoria), "
            "cnh_validade=COALESCE(?, cnh_validade), status=COALESCE(?, status), "
            "nascimento=COALESCE(?, nascimento), atualizado_por=?, atualizado_em=? WHERE id=?",
            (ficha["nome"], ficha["alcunha"], ficha["cpf"], ficha["rg"], ficha["endereco"],
             ficha["pai"], ficha["mae"], ficha["comportamento"], ficha["observacoes"],
             ficha["busca"], ficha.get("cnh_numero"), ficha.get("cnh_categoria"),
             ficha.get("cnh_validade"), ficha.get("status"), ficha.get("nascimento"),
             autor, agora_iso(), sid))
        Handler._gravar_passagens(db, sid, lista, ficha)
        versao = db.execute(
            "INSERT INTO versoes_ficha (ficha_id, ts, editado_por, versao_de_por, versao_de_em, "
            "conflito, dados) VALUES (?,?,?,?,?,?,?)",
            (sid, agora_iso(), autor, antigo["atualizado_por"], antigo["atualizado_em"],
             1 if conflito else 0, json.dumps(antigo, ensure_ascii=False))).lastrowid
        detalhe = Handler._diferencas(antigo, ficha, lista[0], lista[1])
        if conflito:
            detalhe += (" | CONFLITO: a edição partiu de uma versão anterior; havia alteração de "
                        "%s em %s" % (antigo["atualizado_por"], antigo["atualizado_em"]))
        auditar(db, autor, ip, "EDITAR_FICHA_CONFLITO" if conflito else "EDITAR_FICHA",
                ("%s (%s) | %s" % (sid, ficha["nome"], detalhe))[:1150]
                + " | versão anterior nº %d" % versao)
        db.commit()
        resposta = Handler._ficha_completa(db, sid)
        resposta["conflito"] = conflito
        return resposta

    def r_excluir(self, db, u, q, sid):
        if u["papel"] != "admin":
            raise Erro(403, "Somente o administrador (comandante) pode excluir fichas.")
        s = db.execute("SELECT nome FROM suspeitos WHERE id = ?", (sid,)).fetchone()
        if not s:
            raise Erro(404, "Ficha não encontrada.")
        fotos = [r["id"] for r in db.execute("SELECT id FROM fotos WHERE suspeito_id=?", (sid,))]
        db.execute("DELETE FROM fotos WHERE suspeito_id = ?", (sid,))
        db.execute("DELETE FROM passagens WHERE suspeito_id = ?", (sid,))
        db.execute("DELETE FROM veiculos WHERE suspeito_id = ?", (sid,))
        db.execute("DELETE FROM suspeitos WHERE id = ?", (sid,))
        auditar(db, u["usuario"], self.ip, "EXCLUIR_FICHA", "%s (%s)" % (sid, s["nome"]))
        db.commit()
        for fid in fotos:
            try:
                os.remove(caminho(DIR_FOTOS, fid + ".jpg"))
            except FileNotFoundError:
                pass
        self._json(200, {"ok": True})

    def r_enviar_foto(self, db, u, q, sid):
        # X-Foto-Id (opcional): o app repete o envio apos falha de rede sem duplicar.
        pedido = self.headers.get("X-Foto-Id")
        if pedido is not None:
            pedido = pedido.strip()
            if not re.fullmatch(r"[0-9a-f]{32}", pedido):
                raise Erro(400, "X-Foto-Id inválido (32 caracteres hexadecimais).")
        if not db.execute("SELECT 1 FROM suspeitos WHERE id = ?", (sid,)).fetchone():
            raise Erro(404, "Ficha não encontrada.")
        conteudo = self._ler_corpo(MAX_BYTES_FOTO)
        if not db.in_transaction:  # conferir e gravar sem outro envio no meio
            db.execute("BEGIN IMMEDIATE")
        if pedido:
            ja = db.execute("SELECT suspeito_id FROM fotos WHERE id = ?", (pedido,)).fetchone()
            if ja and ja["suspeito_id"] != sid:
                raise Erro(409, "Identificador já utilizado.")
            # Foto ja recebida e depois excluida: o reenvio atrasado nao a ressuscita.
            if ja or db.execute("SELECT 1 FROM auditoria WHERE ficha_id=? AND "
                                "acao='EXCLUIR_FOTO' AND alvo=?",
                                (sid, "%s / %s" % (sid, pedido))).fetchone():
                db.rollback()
                return self._json(200, {"id": pedido})
        if not db.execute("SELECT 1 FROM suspeitos WHERE id = ?", (sid,)).fetchone():
            raise Erro(404, "Ficha não encontrada.")
        qtd = db.execute("SELECT COUNT(*) FROM fotos WHERE suspeito_id = ?", (sid,)).fetchone()[0]
        if qtd >= MAX_FOTOS:
            raise Erro(400, "Limite de %d fotos por ficha atingido." % MAX_FOTOS)
        if not conteudo.startswith(b"\xff\xd8\xff"):
            raise Erro(400, "A foto deve estar no formato JPEG.")
        fid = pedido or uuid.uuid4().hex
        arquivo = caminho(DIR_FOTOS, fid + ".jpg")
        with open(arquivo + ".tmp", "wb") as f:
            f.write(conteudo)
        os.replace(arquivo + ".tmp", arquivo)
        ordem = db.execute("SELECT COALESCE(MAX(ordem), -1) + 1 FROM fotos WHERE suspeito_id=?",
                           (sid,)).fetchone()[0]
        db.execute("INSERT INTO fotos VALUES (?,?,?,?,?,?)",
                   (fid, sid, ordem, len(conteudo), u["usuario"], agora_iso()))
        db.execute("UPDATE suspeitos SET atualizado_por=?, atualizado_em=? WHERE id=?",
                   (u["usuario"], agora_iso(), sid))
        auditar(db, u["usuario"], self.ip, "ADICIONAR_FOTO", "%s / %s" % (sid, fid))
        db.commit()
        self._json(201, {"id": fid})

    def r_obter_foto(self, db, u, q, fid):
        if not db.execute("SELECT 1 FROM fotos WHERE id = ?", (fid,)).fetchone():
            raise Erro(404, "Foto não encontrada.")
        try:
            with open(caminho(DIR_FOTOS, fid + ".jpg"), "rb") as f:
                conteudo = f.read()
        except FileNotFoundError:
            raise Erro(404, "Arquivo da foto não encontrado.")
        registrar_acesso(db, u["usuario"], self.ip, "VER_FOTO")
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(conteudo)))
        self._cabecalhos_comuns()
        self.end_headers()
        self.wfile.write(conteudo)

    def r_excluir_foto(self, db, u, q, fid):
        f = db.execute("SELECT suspeito_id FROM fotos WHERE id = ?", (fid,)).fetchone()
        if not f:
            raise Erro(404, "Foto não encontrada.")
        db.execute("DELETE FROM fotos WHERE id = ?", (fid,))
        db.execute("UPDATE suspeitos SET atualizado_por=?, atualizado_em=? WHERE id=?",
                   (u["usuario"], agora_iso(), f["suspeito_id"]))
        auditar(db, u["usuario"], self.ip, "EXCLUIR_FOTO", "%s / %s" % (f["suspeito_id"], fid))
        db.commit()
        try:
            os.remove(caminho(DIR_FOTOS, fid + ".jpg"))
        except FileNotFoundError:
            pass
        self._json(200, {"ok": True})


_ASSINATURA_PROXY_V2 = b"\r\n\r\n\x00\r\nQUIT\n"


def _eh_local(ip):
    return ip.startswith("127.") or ip in ("::1", "::ffff:127.0.0.1")


def _receber_exato(sock, n):
    dados = b""
    while len(dados) < n:
        parte = sock.recv(n - len(dados))
        if not parte:
            raise ValueError("conexão encerrada no cabeçalho PROXY")
        dados += parte
    return dados


def ler_cabecalho_proxy(sock):
    """Lê o cabeçalho PROXY (v1 ou v2) enviado pelo Tailscale Funnel, se houver.

    Devolve o IP de origem ou None (conexão local comum, sem cabeçalho).
    Só é chamado para conexões vindas de 127.0.0.1: ninguém de fora consegue
    forjar o IP por aqui."""
    espiar = b""
    for _ in range(100):
        espiar = sock.recv(16, socket.MSG_PEEK)
        if not espiar:
            return None
        if len(espiar) >= 16 or not (_ASSINATURA_PROXY_V2.startswith(espiar[:12])
                                      or b"PROXY ".startswith(espiar[:6])):
            break
        time.sleep(0.01)
    if espiar.startswith(b"PROXY "):
        linha = b""
        while not linha.endswith(b"\r\n"):
            linha += _receber_exato(sock, 1)
            if len(linha) > 107:
                raise ValueError("cabeçalho PROXY v1 longo demais")
        partes = linha.decode("ascii", "replace").split()
        if len(partes) >= 3 and partes[1] in ("TCP4", "TCP6"):
            return str(ipaddress.ip_address(partes[2]))
        return None
    if espiar[:12] == _ASSINATURA_PROXY_V2:
        cab = _receber_exato(sock, 16)
        comando, familia = cab[12] & 0x0F, cab[13] >> 4
        corpo = _receber_exato(sock, int.from_bytes(cab[14:16], "big"))
        if comando == 1 and familia == 1 and len(corpo) >= 4:
            return str(ipaddress.IPv4Address(corpo[:4]))
        if comando == 1 and familia == 2 and len(corpo) >= 16:
            ip = ipaddress.IPv6Address(corpo[:16])
            return str(ip.ipv4_mapped or ip)
        return None
    return None


class ServidorHTTPS(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, endereco, contexto):
        super().__init__(endereco, Handler)
        self.contexto = contexto

    def handle_error(self, request, client_address):
        # Celular que perde o sinal no meio da conexao nao e erro do servidor.
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError, ssl.SSLError)):
            super().handle_error(request, client_address)

    def finish_request(self, request, client_address):
        # Limite de conexoes simultaneas: sem ele, centenas de conexoes
        # paradas (slowloris) esgotariam as threads do servidor.
        if not _conexoes.acquire(blocking=False):
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            self._atender(request, client_address)
        finally:
            _conexoes.release()

    def _atender(self, request, client_address):
        # O handshake TLS acontece aqui, ja na thread da requisicao, para que
        # um cliente lento nao trave o servidor inteiro.
        request.settimeout(30)
        if _eh_local(client_address[0]):
            # Conexoes vindas do proprio computador podem ser o Tailscale Funnel,
            # que informa o IP real do celular pelo PROXY protocol.
            try:
                ip_real = ler_cabecalho_proxy(request)
            except (ValueError, OSError):
                return
            if ip_real:
                client_address = (ip_real, 0)
        try:
            seguro = self.contexto.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return
        try:
            self.RequestHandlerClass(seguro, client_address, self)
        finally:
            try:
                seguro.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Painel de administracao (abre no navegador, somente neste computador)
# ---------------------------------------------------------------------------

MINUTOS_SESSAO_PAINEL = 30
_sessoes_painel = {}
_trava_painel = threading.Lock()

_CORES_CLARO = """
--fundo:#ECEFF4;--texto:#1A1F2B;--cartao:#fff;--borda:#D5DAE3;--linha:#E3E7EE;--suave:#5B6475;
--topo:#1B2A4A;--topo-sub:#C9D2E3;--prim:#1B2A4A;--prim-texto:#fff;--titulo:#1B2A4A;
--campo:#fff;--campo-borda:#C3CAD6;--pre:#F5F7FA;--destaque:#C9A227;--link:#1B4FA0;
--ok-f:#E3F2E5;--ok-t:#1E5E22;--novo-f:#FFF4D6;--novo-t:#5C4400;--novo-b:#E8C766;
--erro-f:#FBE4E4;--erro-t:#8E1F1F;--info-f:#EEF1F6;--info-t:#33405A;
--ina-f:#E9ECF1;--ina-t:#5B6475;--bloq-f:#FDEBD8;--bloq-t:#9A3D00;--adm-f:#F6EDCB;--adm-t:#6B5200;
--perigo:#C62828;color-scheme:light;
"""

_CORES_ESCURO = """
--fundo:#111316;--texto:#E3E6EA;--cartao:#1B1E23;--borda:#2E333B;--linha:#2A2E35;--suave:#9AA2AE;
--topo:#0B0C0E;--topo-sub:#9AA2AE;--prim:#C9A227;--prim-texto:#16181B;--titulo:#E0C463;
--campo:#14171B;--campo-borda:#3A404A;--pre:#14171B;--destaque:#C9A227;--link:#8DB4F0;
--ok-f:#16301A;--ok-t:#9BD5A0;--novo-f:#33290C;--novo-t:#F1D58A;--novo-b:#6B5718;
--erro-f:#3A1517;--erro-t:#F3A6A6;--info-f:#1F242C;--info-t:#B8C2D0;
--ina-f:#2A2E35;--ina-t:#9AA2AE;--bloq-f:#3A2410;--bloq-t:#F2B27A;--adm-f:#33290C;--adm-t:#E8CD78;
--perigo:#D84343;color-scheme:dark;
"""

CSS_PAINEL = (":root{%s}:root[data-tema=escuro]{%s}"
              "@media (prefers-color-scheme:dark){:root:not([data-tema=claro]){%s}}"
              % (_CORES_CLARO, _CORES_ESCURO, _CORES_ESCURO)) + """
*{box-sizing:border-box}
body{margin:0;font-family:"Segoe UI",Ubuntu,Roboto,Arial,sans-serif;background:var(--fundo);color:var(--texto);font-size:15px}
a{color:var(--link)}
header{background:var(--topo);color:#fff;padding:14px 24px;display:flex;align-items:center;gap:24px;flex-wrap:wrap}
header b{font-size:18px;margin-right:auto}
header b small{display:block;font-weight:normal;font-size:13px;color:var(--topo-sub)}
header a,header button{color:#fff;text-decoration:none;font-size:15px;background:none;border:0;cursor:pointer;padding:6px 2px;font-family:inherit}
header a.atual{border-bottom:3px solid var(--destaque)}
header button.tema{border:1px solid #ffffff55;border-radius:6px;padding:5px 10px;font-size:13px}
main{max-width:1100px;margin:0 auto;padding:20px 16px 48px}
.cartao{background:var(--cartao);border:1px solid var(--borda);border-radius:10px;padding:18px 20px;margin-bottom:18px}
h1{font-size:20px;margin:0 0 14px}h2{font-size:17px;margin:0 0 12px;color:var(--titulo)}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:9px 8px;border-bottom:1px solid var(--linha);vertical-align:middle}
th{font-size:13px;color:var(--suave);font-weight:600}
td small{color:var(--suave)}
label{display:block;font-size:13px;color:var(--suave);margin:10px 0 4px}
textarea{width:100%;padding:9px 10px;border:1px solid var(--campo-borda);border-radius:6px;font-size:15px;font-family:inherit;resize:vertical;background:var(--campo);color:var(--texto)}
pre.notas{white-space:pre-wrap;background:var(--pre);border-radius:6px;padding:10px;font-size:13px;max-height:260px;overflow:auto}
input,select{width:100%;padding:9px 10px;border:1px solid var(--campo-borda);border-radius:6px;font-size:15px;font-family:inherit;background:var(--campo);color:var(--texto)}
.linha{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:0 14px}
.botao{display:inline-block;background:var(--prim);color:var(--prim-texto);border:0;border-radius:6px;padding:9px 16px;font-size:14px;cursor:pointer;text-decoration:none;font-family:inherit}
.botao.sec{background:transparent;color:var(--titulo);border:1px solid var(--titulo)}
.botao.perigo{background:var(--perigo);color:#fff}
.botao.peq{padding:5px 10px;font-size:13px}
.acoes{display:flex;gap:6px;flex-wrap:wrap;align-items:center}.acoes form{margin:0}
.aviso{padding:11px 14px;border-radius:8px;margin-bottom:16px}
.aviso.ok{background:var(--ok-f);color:var(--ok-t)}.aviso.novo{background:var(--novo-f);color:var(--novo-t);border:1px solid var(--novo-b)}
.aviso.erro{background:var(--erro-f);color:var(--erro-t)}.aviso.info{background:var(--info-f);color:var(--info-t)}
.aviso a{color:inherit}
.etq{display:inline-block;padding:2px 8px;border-radius:10px;font-size:12px;font-weight:600}
.etq.ativo{background:var(--ok-f);color:var(--ok-t)}.etq.inativo{background:var(--ina-f);color:var(--ina-t)}
.etq.bloq{background:var(--bloq-f);color:var(--bloq-t)}.etq.admin{background:var(--adm-f);color:var(--adm-t)}
.etq.perigo{background:var(--erro-f);color:var(--erro-t)}
.codigo{font-family:Consolas,"Ubuntu Mono",monospace;font-size:24px;letter-spacing:1px;color:var(--titulo);font-weight:bold}
.mono{font-family:Consolas,"Ubuntu Mono",monospace}
.dica{color:var(--suave);font-size:13px}
.entrada{max-width:380px;margin:60px auto}
.rolagem{overflow-x:auto}
.dados{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:4px 18px}
.dados div{padding:6px 0;border-bottom:1px solid var(--linha)}
.dados span{display:block;font-size:12px;color:var(--suave)}
.fotos{display:flex;gap:10px;flex-wrap:wrap}
.fotos img{height:180px;max-width:100%;border-radius:8px;border:1px solid var(--borda);object-fit:cover}
.miniatura{width:44px;height:44px;border-radius:6px;object-fit:cover;border:1px solid var(--borda);display:block}
table.edicao td{padding:4px;border:0}table.edicao input{padding:7px 8px}
"""

JS_PAINEL = """
(function(){var t=localStorage.getItem("kp_tema");
if(t!=="claro"&&t!=="escuro")t="auto";document.documentElement.setAttribute("data-tema",t);})();
function rotuloTema(){var b=document.getElementById("btema");if(!b)return;
var t=document.documentElement.getAttribute("data-tema");
b.textContent={auto:"Tema: automático",claro:"Tema: claro",escuro:"Tema: escuro"}[t];}
function trocarTema(){var o=["auto","claro","escuro"],
t=o[(o.indexOf(document.documentElement.getAttribute("data-tema"))+1)%3];
localStorage.setItem("kp_tema",t);document.documentElement.setAttribute("data-tema",t);rotuloTema();}
document.addEventListener("DOMContentLoaded",function(){rotuloTema();
var b=document.getElementById("btema");if(b)b.addEventListener("click",trocarTema);});
function gerarSenha(id){var a="abcdefghjkmnpqrstuvwxyzACDEFGHJKLMNPQRSTUVWXYZ2345679",
r=new Uint32Array(10),s="";crypto.getRandomValues(r);
for(var i=0;i<10;i++)s+=a[r[i]%a.length];
document.querySelectorAll("#"+id+" input[name=senha],#"+id+" input[name=senha2]").forEach(
function(e){e.type="text";e.value=s;});}
function novaLinha(tabela){var t=document.getElementById(tabela),m=document.getElementById(tabela+"-modelo");
var n=t.querySelectorAll("tr.item").length;if(n>=parseInt(t.getAttribute("data-max"),10))return;
var tr=document.createElement("tr");tr.className="item";tr.innerHTML=m.innerHTML.split("__N__").join(n);
t.appendChild(tr);}
"""


def _e(texto):
    return html.escape("" if texto is None else str(texto), quote=True)


def _selo_falhas():
    try:
        db = abrir_db()
        try:
            n = db.execute("SELECT COUNT(*) FROM falhas WHERE resolvida=0").fetchone()[0]
        finally:
            db.close()
    except sqlite3.Error:
        return ""
    return " (%d)" % n if n else ""


class HandlerPainel(BaseHTTPRequestHandler):
    server_version = "KeepPolicial-Painel"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, formato, *args):
        pass

    def do_GET(self):
        self._tratar("GET")

    def do_POST(self):
        self._tratar("POST")

    # -- infraestrutura ----------------------------------------------------

    def _tratar(self, metodo):
        try:
            porta = self.server.server_address[1]
            host = self.headers.get("Host", "")
            # Bloqueia sites externos que tentem usar o painel (DNS rebinding / CSRF).
            if host not in ("127.0.0.1:%d" % porta, "localhost:%d" % porta):
                return self._html(400, "Endereço não permitido.")
            self.form = {}
            if metodo == "POST":
                origem = self.headers.get("Origin")
                if origem and origem != "http://" + host:
                    return self._html(403, "Origem não permitida.")
                tamanho = int(self.headers.get("Content-Length", "0") or 0)
                if tamanho > 256 * 1024:
                    self.close_connection = True
                    return self._html(413, "Formulário grande demais.")
                bruto = self.rfile.read(tamanho).decode("utf-8", "replace") if tamanho else ""
                self.form = {k: v[0] for k, v in parse_qs(bruto, keep_blank_values=True).items()}
            url = urlparse(self.path)
            _contexto.dispositivo = "painel do servidor"
            db = abrir_db()
            try:
                self._rotear(db, metodo, url.path, parse_qs(url.query))
            finally:
                db.close()
        except Exception:
            detalhe = traceback.format_exc()
            sys.stderr.write(limpar_texto(detalhe) + "\n")
            registrar_falha("painel", "Erro interno no painel em %s %s" % (
                metodo, urlparse(self.path).path), detalhe, "", VERSAO)
            self.close_connection = True
            self._html(500, "Erro interno no painel.")

    def _enviar(self, status, corpo, extras=()):
        dados = corpo.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(dados)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        # "same-origin" (e nao "no-referrer"): com no-referrer o navegador envia
        # Origin: null nos formularios e a conferencia de origem os recusaria.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
                         "script-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
        for nome, valor in extras:
            self.send_header(nome, valor)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(dados)

    def _html(self, status, mensagem):
        self._enviar(status, self._pagina("Keep Policial", "<div class='cartao'>%s</div>"
                                          % _e(mensagem)))

    def _redirecionar(self, destino, extras=()):
        self.send_response(303)
        self.send_header("Location", destino)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for nome, valor in extras:
            self.send_header(nome, valor)
        self.end_headers()

    def _cookie_sid(self):
        for parte in self.headers.get("Cookie", "").split(";"):
            nome, _, valor = parte.strip().partition("=")
            if nome == "kp_painel":
                return valor
        return ""

    def _sessao(self, db):
        sid = self._cookie_sid()
        with _trava_painel:
            s = _sessoes_painel.get(sid)
            if not s or s["expira"] < time.time():
                _sessoes_painel.pop(sid, None)
                return None
            s["expira"] = time.time() + MINUTOS_SESSAO_PAINEL * 60
        u = db.execute("SELECT * FROM usuarios WHERE id=? AND ativo=1 AND papel='admin'",
                       (s["uid"],)).fetchone()
        # Senha trocada (painel ou terminal) derruba as sessoes abertas com a antiga.
        if not u or u["senha_hash"] != s["senha_hash"]:
            with _trava_painel:
                _sessoes_painel.pop(sid, None)
            return None
        s["usuario"] = u
        return s

    def _avisar(self, s, tipo, msg):
        s["aviso"] = (tipo, msg)

    def _pagina(self, titulo, corpo, s=None, atual=""):
        cfg = carregar_config()
        nav = ""
        if s:
            itens = [("/", "Policiais"), ("/fichas", "Fichas"), ("/avisos", "Avisos"), ("/auditoria", "Auditoria"),
                     ("/falhas", "Falhas%s" % _selo_falhas()),
                     ("/atualizacoes", "Atualizações"), ("/config", "Configurações")]
            nav = "".join("<a href='%s'%s>%s</a>" % (h, " class='atual'" if h == atual else "", t)
                          for h, t in itens)
            nav += ("<form method='post' action='/sair' style='margin:0'>"
                    "<input type='hidden' name='csrf' value='%s'>"
                    "<button title='Sair do painel'>Sair (%s)</button></form>"
                    % (_e(s["csrf"]), _e(s["usuario"]["usuario"])))
        aviso = ""
        if s and s.get("aviso"):
            tipo, msg = s.pop("aviso")
            aviso = "<div class='aviso %s'>%s</div>" % (tipo, _e(msg))
        if s and atual != "/atualizacoes":
            est = estado_atualizacao()
            if est.get("baixada") and not est.get("pedido_instalacao"):
                aviso += ("<div class='aviso novo'><b>Nova versão do servidor baixada: %s</b> "
                          "(atual: %s). <form method='post' action='/atualizacoes/instalar' "
                          "style='display:inline;margin-left:8px'><input type='hidden' "
                          "name='csrf' value='%s'><button class='botao peq'>Instalar agora"
                          "</button></form> <a href='/atualizacoes'>Ver detalhes</a></div>"
                          % (_e(est["baixada"]), _e(VERSAO), _e(s["csrf"])))
        return ("<!DOCTYPE html><html lang='pt-BR'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>%s - Keep Policial</title><style>%s</style><script>%s</script></head>"
                "<body><header><b>Keep Policial<small>%s - painel do administrador - versão %s"
                "</small></b>%s<button type='button' class='tema' id='btema' "
                "title='Alternar entre automático, claro e escuro'>Tema</button></header>"
                "<main>%s%s</main></body></html>"
                % (_e(titulo), CSS_PAINEL, JS_PAINEL, _e(cfg["nome_destacamento"]),
                   VERSAO.rsplit(".", 1)[0], nav, aviso, corpo))

    # -- roteamento --------------------------------------------------------

    def _rotear(self, db, metodo, rota, q):
        if metodo == "POST" and rota == "/entrar":
            return self._p_entrar(db)
        if metodo == "POST" and rota == "/primeiro-admin":
            return self._p_primeiro_admin(db)
        s = self._sessao(db)
        if not s:
            if metodo == "GET" and rota == "/":
                return self._g_entrada(db)
            return self._redirecionar("/")
        if metodo == "POST" and not hmac.compare_digest(self.form.get("csrf", ""), s["csrf"]):
            return self._html(403, "Formulário expirado. Volte e tente novamente.")
        autor = s["usuario"]["usuario"]
        achou = re.fullmatch(r"/usuarios/(\d+)(/ativar|/remover)?", rota)
        achou_aviso = re.fullmatch(r"/avisos/(\d+)/ativar", rota)
        achou_ficha = re.fullmatch(r"/fichas/([0-9a-f]{32})(/editar)?", rota)
        achou_foto = re.fullmatch(r"/fichas/foto/([0-9a-f]{32})", rota)
        if metodo == "GET" and rota == "/fichas":
            return self._g_fichas(db, s, q)
        achou_versao = re.fullmatch(r"/fichas/([0-9a-f]{32})/versoes(?:/(\d{1,12}))?", rota)
        if metodo == "GET" and achou_versao:  # vale tambem para ficha ja excluida
            return self._g_versoes(db, s, achou_versao.group(1), achou_versao.group(2))
        if metodo == "GET" and achou_foto:
            return self._g_foto(db, achou_foto.group(1))
        if achou_ficha:
            sid = achou_ficha.group(1)
            if not db.execute("SELECT 1 FROM suspeitos WHERE id=?", (sid,)).fetchone():
                return self._html(404, "Ficha não encontrada (pode ter sido excluída).")
            if metodo == "GET" and not achou_ficha.group(2):
                return self._g_ficha(db, s, sid)
            if metodo == "GET":
                return self._g_editar_ficha(db, s, sid)
            if metodo == "POST" and achou_ficha.group(2):
                return self._p_editar_ficha(db, s, sid, autor)
        try:
            if metodo == "GET" and rota == "/avisos":
                return self._g_avisos(db, s)
            if metodo == "POST" and rota == "/avisos/novo":
                aid = op_publicar_aviso(db, self.form.get("titulo"), self.form.get("mensagem"),
                                        autor, "painel")
                self._avisar(s, "ok", "Aviso nº %d publicado. Os policiais verão o pop-up ao "
                                      "abrir o aplicativo." % aid)
                return self._redirecionar("/avisos")
            if metodo == "POST" and achou_aviso:
                ativo = self.form.get("valor") == "1"
                titulo = op_definir_aviso_ativo(db, int(achou_aviso.group(1)), ativo, autor,
                                                "painel")
                self._avisar(s, "ok", "Aviso '%s' %s." % (titulo, "reativado" if ativo
                                                          else "encerrado"))
                return self._redirecionar("/avisos")
            if metodo == "GET" and rota == "/falhas":
                return self._g_falhas(db, s)
            if metodo == "POST" and rota == "/falhas/resolver":
                db.execute("UPDATE falhas SET resolvida=1 WHERE resolvida=0")
                auditar(db, autor, "painel", "RESOLVER_FALHAS", "todas")
                db.commit()
                self._avisar(s, "ok", "Falhas marcadas como resolvidas.")
                return self._redirecionar("/falhas")
            if metodo == "POST" and rota == "/falhas/telegram":
                return self._p_telegram(db, s, autor)
            if metodo == "POST" and rota == "/falhas/telegram/detectar":
                cfg = carregar_config()
                if not cfg.get("telegram_token"):
                    raise ValueError("Salve primeiro o token do bot.")
                chats = [u.get("message", {}).get("chat", {}).get("id")
                         for u in (_telegram_api(cfg["telegram_token"], "getUpdates") or [])]
                chats = [c for c in chats if c is not None]
                if not chats:
                    raise ValueError("Nenhuma mensagem encontrada. Abra o seu bot no Telegram, "
                                     "envie qualquer mensagem (ex.: oi) e tente de novo.")
                cfg["telegram_chat"] = str(chats[-1])
                salvar_config(cfg)
                auditar(db, autor, "painel", "CONFIG_TELEGRAM", "chat detectado")
                db.commit()
                self._avisar(s, "ok", "Chat detectado e salvo. Agora clique em 'Enviar teste'.")
                return self._redirecionar("/falhas")
            if metodo == "POST" and rota == "/falhas/telegram/teste":
                enviar_telegram("Keep Policial - teste: as falhas do servidor '%s' (versao %s) "
                                "chegarao aqui." % (carregar_config().get("nome_destacamento"),
                                                    VERSAO))
                self._avisar(s, "ok", "Mensagem de teste enviada. Confira o Telegram.")
                return self._redirecionar("/falhas")
            if metodo == "GET" and rota == "/atualizacoes":
                return self._g_atualizacoes(db, s)
            if metodo == "POST" and rota == "/atualizacoes/verificar":
                est = verificar_atualizacao(forcar=True)
                if est.get("erro"):
                    self._avisar(s, "erro", "Não foi possível consultar o GitHub: %s" % est["erro"])
                elif est.get("baixada"):
                    self._avisar(s, "ok", "Versão %s baixada e conferida. Clique em "
                                          "'Instalar agora'." % est["baixada"])
                else:
                    self._avisar(s, "ok", "O servidor já está na versão mais recente.")
                return self._redirecionar("/atualizacoes")
            if metodo == "POST" and rota == "/atualizacoes/instalar":
                versao = op_pedir_instalacao(db, autor, "painel")
                self._avisar(s, "ok", "Instalação da versão %s solicitada. O servidor será "
                                      "reiniciado em alguns segundos; recarregue esta página."
                             % versao)
                return self._redirecionar("/atualizacoes")
            if metodo == "GET" and rota == "/":
                return self._g_inicio(db, s)
            if metodo == "GET" and rota == "/auditoria":
                return self._g_auditoria(db, s, q)
            if metodo == "GET" and rota == "/config":
                return self._g_config(db, s)
            if metodo == "POST" and rota == "/config":
                return self._p_config(db, s, autor)
            if metodo == "POST" and rota == "/sair":
                with _trava_painel:
                    _sessoes_painel.pop(self._cookie_sid(), None)
                return self._redirecionar("/", [("Set-Cookie", "kp_painel=; Max-Age=0; Path=/")])
            if metodo == "POST" and rota == "/usuarios/novo":
                f = self.form
                if f.get("senha") != f.get("senha2"):
                    raise ValueError("As senhas digitadas não conferem.")
                login = op_criar_usuario(db, f.get("login"), f.get("nome"), f.get("papel"),
                                         f.get("senha"), autor, "painel")
                self._avisar(s, "ok", "Policial '%s' cadastrado. Acesso no app: %s"
                             % (login, texto_acesso(login, carregar_config())))
                return self._redirecionar("/")
            if achou:
                uid = int(achou.group(1))
                if metodo == "GET" and not achou.group(2):
                    return self._g_editar(db, s, uid)
                if metodo == "POST" and not achou.group(2):
                    f = self.form
                    if f.get("senha") != f.get("senha2"):
                        raise ValueError("As senhas digitadas não conferem.")
                    login = op_editar_usuario(db, uid, f.get("login"), f.get("nome"),
                                              f.get("papel"), f.get("senha"), autor, "painel")
                    if uid == s["uid"]:  # quem trocou a propria senha continua nesta aba
                        s["senha_hash"] = db.execute("SELECT senha_hash FROM usuarios WHERE id=?",
                                                     (uid,)).fetchone()[0]
                    self._avisar(s, "ok", "Dados de '%s' salvos%s." % (
                        login, " e senha alterada (sessões abertas foram encerradas)"
                        if f.get("senha") else ""))
                    return self._redirecionar("/")
                if metodo == "POST" and achou.group(2) == "/ativar":
                    ativo = self.form.get("valor") == "1"
                    login = op_definir_ativo(db, uid, ativo, autor, "painel")
                    self._avisar(s, "ok", "Usuário '%s' %s." % (
                        login, "ativado/desbloqueado" if ativo else "desativado"))
                    return self._redirecionar("/")
                if metodo == "POST" and achou.group(2) == "/remover":
                    login = op_remover_usuario(db, uid, autor, "painel")
                    self._avisar(s, "ok", "Usuário '%s' removido." % login)
                    return self._redirecionar("/")
        except ValueError as e:
            self._avisar(s, "erro", str(e))
            volta = rota if (achou and metodo == "POST" and not achou.group(2)) else "/"
            if rota == "/config" or rota.startswith("/avisos") or rota.startswith("/atualizacoes"):
                volta = "/" + rota.split("/")[1]
            return self._redirecionar(volta)
        return self._html(404, "Página não encontrada.")

    # -- entrada -----------------------------------------------------------

    def _g_entrada(self, db, erro=""):
        msg = "<div class='aviso erro'>%s</div>" % _e(erro) if erro else ""
        if not _admins_ativos(db):
            corpo = ("<div class='cartao entrada'><h1>Primeiro acesso</h1>"
                     "<p class='dica'>Nenhum administrador cadastrado. Crie o usuário do "
                     "comandante.</p>%s<form method='post' action='/primeiro-admin' id='fa'>"
                     "<label>Login</label><input name='login' required placeholder='cmt.silva'>"
                     "<label>Nome / graduação</label><input name='nome' placeholder='Cap PM Silva'>"
                     "<label>Senha (mínimo 8)</label><input name='senha' type='password' required>"
                     "<label>Repita a senha</label><input name='senha2' type='password' required>"
                     "<p><button class='botao'>Criar administrador</button></p></form></div>"
                     % msg)
        else:
            corpo = ("<div class='cartao entrada'><h1>Entrar no painel</h1>"
                     "<p class='dica'>Use o login e a senha de um administrador.</p>%s"
                     "<form method='post' action='/entrar'>"
                     "<label>Login</label><input name='usuario' required autofocus>"
                     "<label>Senha</label><input name='senha' type='password' required>"
                     "<p><button class='botao'>Entrar</button></p></form></div>" % msg)
        self._enviar(200, self._pagina("Entrar", corpo))

    def _abrir_sessao(self, uid, senha_hash):
        sid = secrets.token_urlsafe(32)
        with _trava_painel:
            agora = time.time()
            for k in [k for k, v in _sessoes_painel.items() if v["expira"] < agora]:
                del _sessoes_painel[k]
            _sessoes_painel[sid] = {"uid": uid, "senha_hash": senha_hash, "csrf": secrets.token_urlsafe(24),
                                    "expira": agora + MINUTOS_SESSAO_PAINEL * 60}
        self._redirecionar("/", [("Set-Cookie",
                                  "kp_painel=%s; HttpOnly; SameSite=Strict; Path=/" % sid)])

    def _p_entrar(self, db):
        usuario = self.form.get("usuario", "").strip().lower()
        try:
            u = conferir_credenciais(db, usuario, self.form.get("senha", ""), "painel-local",
                                     "LOGIN_PAINEL_FALHOU")
        except Erro as e:
            return self._g_entrada(db, e.mensagem)
        if u["papel"] != "admin":
            db.commit()
            return self._g_entrada(db, "Somente administradores (comandante) acessam o painel.")
        auditar(db, usuario, "painel-local", "LOGIN_PAINEL")
        db.commit()
        self._abrir_sessao(u["id"], u["senha_hash"])

    def _p_primeiro_admin(self, db):
        if _admins_ativos(db):
            return self._redirecionar("/")
        f = self.form
        try:
            if f.get("senha") != f.get("senha2"):
                raise ValueError("As senhas digitadas não conferem.")
            login = op_criar_usuario(db, f.get("login"), f.get("nome"), "admin",
                                     f.get("senha"), "painel-local", "painel")
        except ValueError as e:
            return self._g_entrada(db, str(e))
        u = db.execute("SELECT id, senha_hash FROM usuarios WHERE usuario=?", (login,)).fetchone()
        self._abrir_sessao(u["id"], u["senha_hash"])

    # -- paginas -----------------------------------------------------------

    def _g_inicio(self, db, s):
        cfg = carregar_config()
        porta = int(cfg["porta"])
        enderecos = ["%s:%d" % (ip, porta) for ip in enderecos_locais()]
        publico = cfg.get("endereco_publico") or ""
        lista_end = "".join("<li class='mono'>%s</li>" % _e(x) for x in enderecos) or \
            "<li>(não identificado)</li>"
        acesso = ("<div class='cartao'><h2>Acesso pelos celulares</h2>"
                  "<div class='linha'><div><label>Código de verificação (1º acesso)</label>"
                  "<div class='codigo'>%s</div><p class='dica'>No primeiro acesso a este "
                  "servidor o app mostra este código. O policial confere e confirma uma única "
                  "vez.</p></div><div><label>Endereço pela internet</label>"
                  "<div class='mono' style='font-size:17px'>%s</div>"
                  "<label>Endereços na rede local</label><ul style='margin:4px 0'>%s</ul>"
                  "</div></div><p class='dica'>No aplicativo o policial digita "
                  "<b>login@endereço</b> (como um e-mail) e a senha. A porta %d é a padrão e "
                  "pode ser omitida.</p></div>"
                  % (_e(codigo_verificacao()),
                     _e(publico) if publico else "<span class='dica'>não configurado - "
                     "veja Configurações</span>", lista_end, porta))
        linhas = []
        for u in db.execute("SELECT * FROM usuarios ORDER BY papel, usuario").fetchall():
            bloqueado = usuario_com_bloqueio(db, u["usuario"])
            if not u["ativo"]:
                situacao = "<span class='etq inativo'>Desativado</span>"
            elif bloqueado:
                situacao = "<span class='etq bloq'>Tentativas bloqueadas</span>"
            else:
                situacao = "<span class='etq ativo'>Ativo</span>"
            papel = ("<span class='etq admin'>Administrador</span>" if u["papel"] == "admin"
                     else "Policial")
            csrf = "<input type='hidden' name='csrf' value='%s'>" % _e(s["csrf"])
            botao_ativo = ""
            if u["ativo"]:
                botao_ativo = ("<form method='post' action='/usuarios/%d/ativar'>%s"
                               "<input type='hidden' name='valor' value='0'>"
                               "<button class='botao sec peq'>Desativar</button></form>"
                               % (u["id"], csrf))
            if bloqueado or not u["ativo"]:
                botao_ativo += ("<form method='post' action='/usuarios/%d/ativar'>%s"
                               "<input type='hidden' name='valor' value='1'>"
                               "<button class='botao sec peq'>%s</button></form>"
                               % (u["id"], csrf, "Desbloquear" if u["ativo"] else "Reativar"))
            linhas.append(
                "<tr><td><b>%s</b><br><small class='mono'>%s</small></td><td>%s</td><td>%s</td>"
                "<td>%s</td><td><small>%s</small></td><td><div class='acoes'>"
                "<a class='botao peq' href='/usuarios/%d'>Editar / senha</a>%s</div></td></tr>"
                % (_e(u["usuario"]), _e(texto_acesso(u["usuario"], cfg)), _e(u["nome"]), papel,
                   situacao, _e(u["termo_aceito_em"] or "nunca"), u["id"], botao_ativo))
        tabela = ("<div class='cartao'><h2>Policiais cadastrados</h2><div class='rolagem'><table>"
                  "<tr><th>Login / acesso no app</th><th>Nome</th><th>Perfil</th><th>Situação</th>"
                  "<th>Último aceite do termo</th><th></th></tr>%s</table></div></div>"
                  % ("".join(linhas) or "<tr><td colspan='6'>Nenhum usuário.</td></tr>"))
        novo = ("<div class='cartao'><h2>Cadastrar policial</h2>"
                "<form method='post' action='/usuarios/novo' id='fnovo'>"
                "<input type='hidden' name='csrf' value='%s'><div class='linha'>"
                "<div><label>Login</label><input name='login' required placeholder='sd.silva' "
                "pattern='[a-zA-Z0-9._\\-]{3,40}' title='3 a 40 letras, números, ponto, _ ou -'>"
                "</div><div><label>Nome / graduação</label><input name='nome' "
                "placeholder='Sd PM Silva'></div><div><label>Perfil</label><select name='papel'>"
                "<option value='usuario'>Policial (cria e edita fichas)</option>"
                "<option value='admin'>Administrador (também exclui fichas)</option></select>"
                "</div><div><label>Senha (mínimo 8)</label><input name='senha' type='password' "
                "required minlength='8'></div><div><label>Repita a senha</label>"
                "<input name='senha2' type='password' required minlength='8'></div></div>"
                "<p class='acoes'><button class='botao'>Cadastrar</button>"
                "<button type='button' class='botao sec' onclick=\"gerarSenha('fnovo')\">"
                "Gerar senha</button></p><p class='dica'>Ao gerar, a senha aparece nos campos: "
                "anote e entregue ao policial pessoalmente.</p></form></div>" % _e(s["csrf"]))
        self._enviar(200, self._pagina("Policiais", self._alertas(db, cfg) + acesso + tabela
                                       + novo, s, "/"))

    def _g_editar(self, db, s, uid):
        u = db.execute("SELECT * FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not u:
            return self._html(404, "Usuário não encontrado.")
        opc = "".join("<option value='%s'%s>%s</option>" % (
            v, " selected" if u["papel"] == v else "", t) for v, t in (
            ("usuario", "Policial (cria e edita fichas)"),
            ("admin", "Administrador (também exclui fichas)")))
        csrf = "<input type='hidden' name='csrf' value='%s'>" % _e(s["csrf"])
        corpo = ("<div class='cartao' style='max-width:640px'><h1>Editar: %s</h1>"
                 "<form method='post' action='/usuarios/%d' id='fed'>%s"
                 "<label>Login (usado para entrar no app)</label><input name='login' value='%s' "
                 "required pattern='[a-zA-Z0-9._\\-]{3,40}'>"
                 "<label>Nome / graduação</label><input name='nome' value='%s'>"
                 "<label>Perfil</label><select name='papel'>%s</select>"
                 "<label>Nova senha (deixe em branco para manter a atual)</label>"
                 "<input name='senha' type='password' minlength='8' autocomplete='new-password'>"
                 "<label>Repita a nova senha</label><input name='senha2' type='password' "
                 "minlength='8' autocomplete='new-password'>"
                 "<p class='acoes'><button class='botao'>Salvar</button>"
                 "<button type='button' class='botao sec' onclick=\"gerarSenha('fed')\">"
                 "Gerar senha</button><a class='botao sec' href='/'>Voltar</a></p>"
                 "<p class='dica'>Trocar a senha encerra as sessões abertas desse usuário nos "
                 "celulares.</p></form></div>"
                 "<div class='cartao' style='max-width:640px'><h2>Remover usuário</h2>"
                 "<form method='post' action='/usuarios/%d/remover' "
                 "onsubmit=\"return confirm('Remover definitivamente o usuário %s?')\">%s"
                 "<p class='dica'>O histórico de auditoria é mantido.</p>"
                 "<button class='botao perigo'>Remover</button></form></div>"
                 % (_e(u["usuario"]), uid, csrf, _e(u["usuario"]), _e(u["nome"]), opc,
                    uid, _e(u["usuario"]), csrf))
        self._enviar(200, self._pagina("Editar usuário", corpo, s, "/"))

    # -- fichas ------------------------------------------------------------

    ROTULOS_COMPORTAMENTO = {"": "Não informado", "OBEDIENTE": "Obediente",
                             "RESISTENTE_PASSIVO": "Resistente passivo",
                             "RESISTENTE_ATIVO": "Resistente ativo"}
    ROTULOS_STATUS = {"": "Sem status", "EM_ACOMPANHAMENTO": "Em acompanhamento",
                      "PRESO": "Preso", "FORAGIDO": "Foragido", "INATIVO": "Inativo"}
    POR_PAGINA_FICHAS = 50

    @staticmethod
    def _data_br(iso):
        try:
            return datetime.strptime(iso or "", "%Y-%m-%d").strftime("%d/%m/%Y")
        except ValueError:
            return iso or ""

    @staticmethod
    def _quando(ts):
        """'2026-11-28T14:03:11...' -> '28/11/2026 14:03'."""
        try:
            return datetime.fromisoformat(str(ts)[:19]).strftime("%d/%m/%Y %H:%M")
        except ValueError:
            return ts or ""

    def _etq_comportamento(self, valor):
        classe = {"RESISTENTE_ATIVO": "perigo", "RESISTENTE_PASSIVO": "bloq",
                  "OBEDIENTE": "ativo"}.get(valor, "inativo")
        return "<span class='etq %s'>%s</span>" % (
            classe, _e(self.ROTULOS_COMPORTAMENTO.get(valor, valor)))

    def _etq_status(self, valor):
        if not valor:
            return ""
        classe = {"FORAGIDO": "perigo", "PRESO": "admin", "EM_ACOMPANHAMENTO": "bloq"}.get(
            valor, "inativo")
        return "<span class='etq %s'>%s</span>" % (classe, _e(self.ROTULOS_STATUS.get(valor, valor)))

    def _g_fichas(self, db, s, q):
        termo = (q.get("q") or [""])[0].strip()[:100]
        try:
            pagina = max(1, int((q.get("p") or ["1"])[0]))
        except ValueError:
            pagina = 1
        itens = Handler._buscar_fichas(db, termo)
        total = len(itens)
        n = self.POR_PAGINA_FICHAS
        paginas = max(1, (total + n - 1) // n)
        pagina = min(pagina, paginas)
        linhas = []
        for f in itens[(pagina - 1) * n: pagina * n]:
            capa = ("<img class='miniatura' src='/fichas/foto/%s' alt='' loading='lazy'>"
                    % _e(f["foto_capa"]) if f["foto_capa"] else "")
            linhas.append(
                "<tr><td>%s</td><td><a href='/fichas/%s'><b>%s</b></a>%s</td><td class='mono'>%s"
                "</td><td>%s %s</td><td>%d</td><td><small>%s</small></td>"
                "<td><div class='acoes'><a class='botao sec peq' href='/fichas/%s'>Ver</a>"
                "<a class='botao peq' href='/fichas/%s/editar'>Editar</a></div></td></tr>"
                % (capa, f["id"], _e(f["nome"] or "(sem nome)"),
                   "<br><small>vulgo %s</small>" % _e(f["alcunha"]) if f["alcunha"] else "",
                   _e(f["cpf"]), self._etq_comportamento(f["comportamento"]),
                   self._etq_status(f["status"]), f["qtd_passagens"],
                   _e(self._quando(f["atualizado_em"])), f["id"], f["id"]))
        navegacao = ""
        if paginas > 1:
            def link(pg, texto):
                return "<a class='botao sec peq' href='/fichas?%s'>%s</a>" % (
                    _e(urlencode({"q": termo, "p": pg})), texto)
            navegacao = ("<p class='acoes'>%s<span class='dica'>Página %d de %d</span>%s</p>"
                         % (link(pagina - 1, "&larr; Anterior") if pagina > 1 else "",
                            pagina, paginas,
                            link(pagina + 1, "Próxima &rarr;") if pagina < paginas else ""))
        corpo = ("<div class='cartao'><h2>Fichas cadastradas (%d%s)</h2>"
                 "<form method='get' action='/fichas' class='acoes' style='margin-bottom:12px'>"
                 "<input name='q' value='%s' placeholder='Nome, alcunha, CPF, RG, mãe, REDS ou "
                 "placa' style='max-width:420px' autofocus><button class='botao peq'>Buscar"
                 "</button><a class='botao sec peq' href='/fichas'>Limpar</a></form>"
                 "<div class='rolagem'><table><tr><th></th><th>Nome</th><th>CPF</th>"
                 "<th>Comportamento / status</th><th>Passagens</th><th>Atualizada em</th><th></th>"
                 "</tr>%s</table></div>%s<p class='dica'>As alterações feitas aqui chegam aos "
                 "celulares na próxima sincronização e ficam no histórico da ficha (auditoria)."
                 "</p></div>"
                 % (total, " encontradas" if termo else "", _e(termo),
                    "".join(linhas) or "<tr><td colspan='7'>Nenhuma ficha encontrada.</td></tr>",
                    navegacao))
        self._enviar(200, self._pagina("Fichas", corpo, s, "/fichas"))

    def _g_foto(self, db, fid):
        if not db.execute("SELECT 1 FROM fotos WHERE id = ?", (fid,)).fetchone():
            return self._html(404, "Foto não encontrada.")
        try:
            with open(caminho(DIR_FOTOS, fid + ".jpg"), "rb") as f:
                conteudo = f.read()
        except FileNotFoundError:
            return self._html(404, "Arquivo da foto não encontrado.")
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(conteudo)))
        self.send_header("Cache-Control", "private, max-age=300")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(conteudo)

    def _g_ficha(self, db, s, sid):
        f = Handler._ficha_completa(db, sid)
        auditar(db, s["usuario"]["usuario"], "painel", "VER_FICHA", "%s (%s)" % (sid, f["nome"]))
        db.commit()

        def campo(rotulo, valor, mono=False):
            return "<div><span>%s</span>%s</div>" % (
                rotulo, ("<b class='mono'>%s</b>" if mono else "<b>%s</b>")
                % (_e(valor) if valor else "<small class='dica'>—</small>"))

        cnh_alerta = ""
        if f.get("cnh_validade"):
            try:
                if datetime.strptime(f["cnh_validade"], "%Y-%m-%d").date() < datetime.now().date():
                    cnh_alerta = " <span class='etq perigo'>vencida</span>"
            except ValueError:
                pass
        dados = "".join([
            campo("Nome", f["nome"]), campo("Alcunha", f["alcunha"]),
            campo("CPF", f["cpf"], True), campo("RG", f["rg"], True),
            campo("Nascimento", self._data_br(f.get("nascimento"))),
            campo("Pai", f["pai"]), campo("Mãe", f["mae"]), campo("Endereço", f["endereco"]),
        ])
        cnh = "".join([
            campo("Nº da CNH", f.get("cnh_numero"), True),
            campo("Categoria", f.get("cnh_categoria")),
            "<div><span>Validade</span><b>%s</b>%s</div>" % (
                _e(self._data_br(f.get("cnh_validade"))) or "<small class='dica'>—</small>",
                cnh_alerta),
        ])
        passagens = "".join("<tr><td class='mono'>%s</td><td>%s</td><td>%s</td></tr>" % (
            _e(p["reds"]), _e(p["data"]), _e(p["descricao"])) for p in f["passagens"])
        veiculos = "".join("<tr><td class='mono'><b>%s</b></td><td>%s</td><td>%s</td>"
                           "<td>%s</td></tr>" % (_e(v["placa"]), _e(v["marca"]), _e(v["modelo"]),
                                                 _e(v["cor"])) for v in f["veiculos"])
        fotos = "".join("<a href='/fichas/foto/%s' target='_blank'><img src='/fichas/foto/%s' "
                        "alt='Foto'></a>" % (x, x) for x in f["fotos"])
        historico = "".join(
            "<tr><td class='mono'><small>%s</small></td><td>%s<br><small>%s</small></td>"
            "<td>%s</td><td><small>%s</small></td></tr>" % (
                _e(self._quando(r["ts"])), _e(r["usuario"]), _e(r["dispositivo"] or r["ip"]),
                _e(r["acao"]), _e(r["alvo"]))
            for r in db.execute("SELECT * FROM auditoria WHERE ficha_id=? ORDER BY id DESC "
                                "LIMIT 100", (sid,)))
        corpo = (
            "<div class='cartao'><div class='acoes' style='justify-content:space-between'>"
            "<h1 style='margin:0'>%s</h1><div class='acoes'>"
            "<a class='botao' href='/fichas/%s/editar'>Editar ficha</a>"
            "<a class='botao sec' href='/fichas/%s/versoes'>Versões anteriores (%d)</a>"
            "<a class='botao sec' href='/fichas'>Voltar à lista</a></div></div>"
            "<p>%s %s</p><p class='dica'>Criada por %s em %s · última alteração por %s em %s</p>"
            "</div>"
            "<div class='cartao'><h2>Dados pessoais</h2><div class='dados'>%s</div>"
            "<label>Observações</label><pre class='notas'>%s</pre></div>"
            "<div class='cartao'><h2>CNH</h2><div class='dados'>%s</div></div>"
            "<div class='cartao'><h2>Passagens (%d)</h2><div class='rolagem'><table>"
            "<tr><th>REDS</th><th>Data</th><th>Descrição</th></tr>%s</table></div></div>"
            "<div class='cartao'><h2>Veículos (%d)</h2><div class='rolagem'><table>"
            "<tr><th>Placa</th><th>Marca</th><th>Modelo</th><th>Cor</th></tr>%s</table></div></div>"
            "<div class='cartao'><h2>Fotos (%d)</h2>%s</div>"
            "<div class='cartao'><h2>Histórico da ficha</h2><div class='rolagem'><table>"
            "<tr><th>Quando</th><th>Quem / aparelho</th><th>Ação</th><th>Detalhe</th></tr>%s"
            "</table></div></div>"
            % (_e(f["nome"] or f["alcunha"]), sid, sid,
               db.execute("SELECT COUNT(*) FROM versoes_ficha WHERE ficha_id=?",
                          (sid,)).fetchone()[0],
               self._etq_comportamento(f["comportamento"]), self._etq_status(f.get("status")),
               _e(f["criado_por"]), _e(self._quando(f["criado_em"])), _e(f["atualizado_por"]),
               _e(self._quando(f["atualizado_em"])),
               dados, _e(f["observacoes"]) or "—", cnh,
               len(f["passagens"]), passagens or "<tr><td colspan='3'>Nenhuma.</td></tr>",
               len(f["veiculos"]), veiculos or "<tr><td colspan='4'>Nenhum.</td></tr>",
               len(f["fotos"]), "<div class='fotos'>%s</div>" % fotos if fotos else
               "<p class='dica'>Sem fotos. As fotos são enviadas pelo aplicativo.</p>",
               historico or "<tr><td colspan='4'>Sem registros.</td></tr>"))
        self._enviar(200, self._pagina(f["nome"] or "Ficha", corpo, s, "/fichas"))

    def _g_versoes(self, db, s, sid, numero=None):
        """Conteudo completo que a ficha tinha antes de cada edicao (so administrador)."""
        if numero is None:
            linhas = "".join(
                "<tr><td><a href='/fichas/%s/versoes/%d'>nº %d</a></td><td class='mono'>%s</td>"
                "<td>%s</td><td><small>%s em %s</small></td><td>%s</td></tr>" % (
                    sid, v["id"], v["id"], _e(self._quando(v["ts"])), _e(v["editado_por"]),
                    _e(v["versao_de_por"]), _e(self._quando(v["versao_de_em"])),
                    "<span class='etq perigo'>conflito</span>" if v["conflito"] else "")
                for v in db.execute("SELECT * FROM versoes_ficha WHERE ficha_id=? "
                                    "ORDER BY id DESC LIMIT 200", (sid,)))
            corpo = ("<div class='cartao'><h1>Versões anteriores</h1><p class='acoes'>"
                     "<a class='botao sec' href='/fichas/%s'>Voltar à ficha</a></p>"
                     "<div class='rolagem'><table><tr><th>Versão</th><th>Substituída em</th>"
                     "<th>Por</th><th>Tinha sido gravada por</th><th></th></tr>%s</table></div>"
                     "</div>" % (sid, linhas or "<tr><td colspan='5'>Nenhuma.</td></tr>"))
            return self._enviar(200, self._pagina("Versões", corpo, s, "/fichas"))
        v = db.execute("SELECT * FROM versoes_ficha WHERE id=? AND ficha_id=?",
                       (int(numero), sid)).fetchone()
        if not v:
            return self._html(404, "Versão não encontrada.")
        dados = json.loads(v["dados"])
        auditar(db, s["usuario"]["usuario"], "painel", "VER_FICHA",
                "%s (%s) | versão anterior nº %d" % (sid, dados.get("nome", ""), v["id"]))
        db.commit()

        def valor(x):
            if isinstance(x, list):
                return "<br>".join(
                    _e(" | ".join("%s: %s" % (k, c) for k, c in i.items() if c)
                       if isinstance(i, dict) else i) for i in x) or "—"
            return "<span style='white-space:pre-wrap'>%s</span>" % (_e(x) or "—")

        linhas = "".join("<tr><th style='text-align:left'>%s</th><td>%s</td></tr>"
                         % (_e(k), valor(x)) for k, x in dados.items())
        corpo = ("<div class='cartao'><h1>Versão anterior nº %d</h1><p class='dica'>Substituída "
                 "em %s por %s.</p><p class='acoes'><a class='botao sec' "
                 "href='/fichas/%s/versoes'>Voltar</a></p><div class='rolagem'><table>%s</table>"
                 "</div></div>" % (v["id"], _e(self._quando(v["ts"])), _e(v["editado_por"]),
                                   sid, linhas))
        self._enviar(200, self._pagina("Versão anterior", corpo, s, "/fichas"))

    def _dados_do_formulario(self):
        """Converte o formulario do painel no mesmo formato JSON que o app envia."""
        f = self.form
        dados = {c: f.get(c, "") for c in LIMITES}
        for c in ("comportamento", "status", "cnh_numero", "cnh_categoria", "cnh_validade",
                  "nascimento", "base_atualizado_em"):
            dados[c] = f.get(c, "")
        dados["passagens"] = []
        for i in range(MAX_PASSAGENS + 1):
            if "p_reds_%d" % i not in f:
                break
            dados["passagens"].append({"reds": f.get("p_reds_%d" % i, ""),
                                       "data": f.get("p_data_%d" % i, ""),
                                       "descricao": f.get("p_descr_%d" % i, "")})
        dados["veiculos"] = []
        for i in range(MAX_VEICULOS + 1):
            if "v_placa_%d" % i not in f:
                break
            dados["veiculos"].append({c: f.get("v_%s_%d" % (c, i), "") for c in LIMITES_VEICULO})
        return dados

    def _g_editar_ficha(self, db, s, sid, dados=None, erro="", status=200):
        if dados is None:
            dados = Handler._ficha_completa(db, sid)
            dados["base_atualizado_em"] = dados["atualizado_em"]
            auditar(db, s["usuario"]["usuario"], "painel", "VER_FICHA",
                    "%s (%s) | aberta para edição" % (sid, dados["nome"]))
            db.commit()
        d = {k: ("" if v is None else v) for k, v in dados.items()}

        def entrada(nome, rotulo, extra=""):
            limite = LIMITES.get(nome)
            return "<div><label>%s</label><input name='%s' value='%s'%s%s></div>" % (
                rotulo, nome, _e(d.get(nome, "")),
                " maxlength='%d'" % limite if limite else "", extra)

        def selecao(nome, rotulo, opcoes):
            atual = d.get(nome, "")
            return "<div><label>%s</label><select name='%s'>%s</select></div>" % (
                rotulo, nome, "".join("<option value='%s'%s>%s</option>" % (
                    _e(v), " selected" if v == atual else "", _e(t)) for v, t in opcoes))

        def linha_passagem(i, p):
            return ("<td><input name='p_reds_%s' value='%s' maxlength='%d' class='mono'></td>"
                    "<td><input name='p_data_%s' value='%s' maxlength='10' "
                    "placeholder='dd/mm/aaaa'></td><td><input name='p_descr_%s' value='%s' "
                    "maxlength='%d'></td>" % (i, _e(p.get("reds", "")), LIMITE_REDS, i,
                                              _e(p.get("data", "")), i,
                                              _e(p.get("descricao", "")), LIMITE_DESCR_PASSAGEM))

        def linha_veiculo(i, v):
            return "".join("<td><input name='v_%s_%s' value='%s' maxlength='%d'%s></td>" % (
                c, i, _e(v.get(c, "")), lim, " class='mono'" if c == "placa" else "")
                for c, lim in (("placa", 8), ("marca", 40), ("modelo", 60), ("cor", 30)))

        passagens = list(d.get("passagens") or []) + [{}]
        veiculos = list(d.get("veiculos") or []) + [{}]
        tab_p = "".join("<tr class='item'>%s</tr>" % linha_passagem(i, p)
                        for i, p in enumerate(passagens[:MAX_PASSAGENS]))
        tab_v = "".join("<tr class='item'>%s</tr>" % linha_veiculo(i, v)
                        for i, v in enumerate(veiculos[:MAX_VEICULOS]))
        msg = "<div class='aviso erro'>%s</div>" % _e(erro) if erro else ""
        corpo = (
            "%s<form method='post' action='/fichas/%s/editar'>"
            "<input type='hidden' name='csrf' value='%s'>"
            "<input type='hidden' name='base_atualizado_em' value='%s'>"
            "<div class='cartao'><div class='acoes' style='justify-content:space-between'>"
            "<h1 style='margin:0'>Editar ficha</h1><div class='acoes'>"
            "<button class='botao'>Salvar alterações</button>"
            "<a class='botao sec' href='/fichas/%s'>Cancelar</a></div></div></div>"
            "<div class='cartao'><h2>Dados pessoais</h2><div class='linha'>%s%s%s%s%s%s%s</div>"
            "<div class='linha'>%s</div><div class='linha'>%s%s</div>"
            "<label>Observações (até %d caracteres)</label>"
            "<textarea name='observacoes' rows='3' maxlength='%d'>%s</textarea></div>"
            "<div class='cartao'><h2>CNH</h2><div class='linha'>%s%s%s</div></div>"
            "<div class='cartao'><h2>Passagens</h2><p class='dica'>Para remover uma passagem, "
            "apague o REDS e a descrição dela.</p><div class='rolagem'><table class='edicao' "
            "id='tpass' data-max='%d'><tr><th style='width:24%%'>REDS</th><th style='width:16%%'>Data</th><th>Descrição</th></tr>%s"
            "</table></div><template id='tpass-modelo'>%s</template>"
            "<p><button type='button' class='botao sec peq' onclick=\"novaLinha('tpass')\">"
            "+ Adicionar passagem</button></p></div>"
            "<div class='cartao'><h2>Veículos</h2><p class='dica'>Para remover um veículo, "
            "apague todos os campos dele.</p><div class='rolagem'><table class='edicao' "
            "id='tveic' data-max='%d'><tr><th>Placa</th><th>Marca</th><th>Modelo</th>"
            "<th>Cor</th></tr>%s</table></div><template id='tveic-modelo'>%s</template>"
            "<p><button type='button' class='botao sec peq' onclick=\"novaLinha('tveic')\">"
            "+ Adicionar veículo</button></p></div>"
            "<p class='acoes'><button class='botao'>Salvar alterações</button>"
            "<a class='botao sec' href='/fichas/%s'>Cancelar</a></p>"
            "<p class='dica'>As fotos são incluídas e removidas pelo aplicativo.</p></form>"
            % (msg, sid, _e(s["csrf"]), _e(d.get("base_atualizado_em", "")), sid,
               entrada("nome", "Nome"), entrada("alcunha", "Alcunha"),
               entrada("cpf", "CPF", " class='mono'"), entrada("rg", "RG", " class='mono'"),
               entrada("nascimento", "Nascimento", " type='date'"),
               selecao("comportamento", "Comportamento",
                       list(self.ROTULOS_COMPORTAMENTO.items())),
               selecao("status", "Status operacional", list(self.ROTULOS_STATUS.items())),
               entrada("endereco", "Endereço"), entrada("pai", "Pai"), entrada("mae", "Mãe"),
               LIMITES["observacoes"], LIMITES["observacoes"], _e(d.get("observacoes", "")),
               entrada("cnh_numero", "Nº da CNH (11 dígitos)",
                       " maxlength='11' inputmode='numeric' class='mono'"),
               selecao("cnh_categoria", "Categoria",
                       [(c, c or "Não informada") for c in CNH_CATEGORIAS]),
               entrada("cnh_validade", "Validade", " type='date'"),
               MAX_PASSAGENS, tab_p, linha_passagem("__N__", {}),
               MAX_VEICULOS, tab_v, linha_veiculo("__N__", {}), sid))
        self._enviar(status, self._pagina("Editar ficha", corpo, s, "/fichas"))

    def _p_editar_ficha(self, db, s, sid, autor):
        dados = self._dados_do_formulario()
        atual = db.execute("SELECT atualizado_por, atualizado_em FROM suspeitos WHERE id=?",
                           (sid,)).fetchone()
        if dados.get("base_atualizado_em") != atual["atualizado_em"]:
            # Alguem (app ou outro painel) alterou a ficha durante a edicao: mostra o aviso
            # e mantem o que foi digitado; um novo "Salvar" confirma a substituicao.
            dados["base_atualizado_em"] = atual["atualizado_em"]
            return self._g_editar_ficha(
                db, s, sid, dados, "Esta ficha foi alterada por %s em %s enquanto você "
                "editava. Confira a ficha atual (abra em outra aba) e, se quiser manter os "
                "dados abaixo, clique em Salvar alterações de novo." % (
                    atual["atualizado_por"], self._quando(atual["atualizado_em"])), 409)
        try:
            Handler._aplicar_edicao(db, sid, dados, autor, "painel")
        except Erro as e:
            db.rollback()
            return self._g_editar_ficha(db, s, sid, dados, e.mensagem, 400)
        self._avisar(s, "ok", "Ficha salva. Os celulares recebem a alteração na próxima "
                              "sincronização.")
        return self._redirecionar("/fichas/%s" % sid)

    def _alertas(self, db, cfg):
        """Avisos de saude do sistema na pagina inicial do painel."""
        out = []
        publico = (cfg.get("endereco_publico") or "").strip()
        if not publico:
            out.append("<b>Endereço pela internet não configurado.</b> Os celulares só "
                       "conectam dentro do Wi-Fi do quartel; no 4G não funciona. Preencha em "
                       "<a href='/config'>Configurações</a> (nome terminado em .ts.net).")
        elif re.fullmatch(r"(\d{1,3}\.){3}\d{1,3}(:\d+)?", publico):
            out.append("<b>O endereço pela internet é um número de IP.</b> IPs da rede local "
                       "(192.168...) não funcionam no 4G. Use o nome .ts.net em "
                       "<a href='/config'>Configurações</a>.")
        ontem = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 86400))
        anormais = db.execute("SELECT DISTINCT usuario FROM auditoria WHERE "
                              "acao='VOLUME_ANORMAL' AND ts > ?", (ontem,)).fetchall()
        if anormais:
            out.append("<b>Volume anormal de acessos nas últimas 24 horas:</b> %s. Confira em "
                       "<a href='/auditoria'>Auditoria</a>."
                       % _e(", ".join(r["usuario"] for r in anormais)))
        if atualizador_antigo():
            out.append("<b>Reforce o instalador de atualizações:</b> rode uma vez "
                       "<span class='mono'>sudo ./instalar.sh</span> com a pasta do pacote mais "
                       "novo. Os dados são mantidos.")
        idade = idade_ultimo_backup_horas()
        if idade is None:
            out.append("<b>Ainda não há backup automático.</b> O primeiro é feito poucos "
                       "minutos após o servidor iniciar. Se esta mensagem continuar, veja "
                       "<a href='/falhas'>Falhas</a>.")
        elif idade > 2 * HORAS_ENTRE_BACKUPS:
            out.append("<b>O último backup tem %d horas.</b> Veja <a href='/falhas'>Falhas</a>."
                       % idade)
        alvo = versao_tupla(VERSAO)[:2]
        antigos = [r["usuario"] + " (" + r["versao_app"] + ")" for r in db.execute(
            "SELECT d.usuario, d.versao_app FROM dispositivos d JOIN usuarios u "
            "ON u.usuario = d.usuario WHERE u.ativo = 1")
            if versao_tupla(r["versao_app"])[:2] < alvo]
        sem_info = [r["usuario"] for r in db.execute(
            "SELECT usuario FROM usuarios WHERE ativo = 1 AND usuario NOT IN "
            "(SELECT usuario FROM dispositivos)")]
        if antigos:
            out.append("<b>Aplicativo desatualizado:</b> %s. Peça para abrir o app e "
                       "instalar a atualização." % _e(", ".join(antigos)))
        if sem_info:
            out.append("Sem informação de versão do app (ainda não acessaram com a versão 3.1 "
                       "ou mais nova): %s." % _e(", ".join(sem_info)))
        return "".join("<div class='aviso novo'>%s</div>" % t if not t.startswith("Sem inf")
                       else "<div class='aviso info'>%s"
                            "</div>" % t for t in out)

    def _g_falhas(self, db, s):
        csrf = "<input type='hidden' name='csrf' value='%s'>" % _e(s["csrf"])
        abertas = db.execute("SELECT * FROM falhas WHERE resolvida=0 ORDER BY ultima_em DESC "
                             "LIMIT 100").fetchall()
        linhas = "".join(
            "<tr><td>#%d</td><td class='mono'><b>%s</b></td><td>%s</td><td>%s</td>"
            "<td><b>%s</b><pre class='notas'>%s</pre></td>"
            "<td>%d</td><td class='mono'>%s</td></tr>" % (
                f["id"], _e(f["codigo"] or "-"), _e(f["origem"]), _e(f["versao"] or "-"),
                _e(f["titulo"]), _e(f["detalhe"][:1500]), f["ocorrencias"], _e(f["ultima_em"]))
            for f in abertas)
        cfg = carregar_config()
        token = cfg.get("telegram_token", "")
        token_vis = (token.split(":")[0] + ":••••••" + token[-4:]) if token else "não configurado"
        telegram = (
            "<div class='cartao'><h2>Receber as falhas no Telegram</h2>"
            "<p class='dica'>Cada falha NOVA (e quando uma falha se repete 10, 100 ou 1000 vezes) "
            "é enviada ao desenvolvedor por um bot do Telegram, já sem dados pessoais e sem o "
            "login do policial. Como configurar: 1) no Telegram, fale com <b>@BotFather</b>, "
            "envie <span class='mono'>/newbot</span> e copie o token; 2) cole o token abaixo e "
            "salve; 3) mande qualquer mensagem para o seu bot e clique em <b>Detectar meu "
            "chat</b>; 4) clique em <b>Enviar teste</b>.</p>"
            "<p>Situação: <b>%s</b> | Token: <span class='mono'>%s</span> | Chat: "
            "<span class='mono'>%s</span></p>"
            "<form method='post' action='/falhas/telegram'>%s"
            "<label>Token do bot (deixe em branco para manter o atual)</label>"
            "<input name='token' autocomplete='off' placeholder='123456789:AA...'>"
            "<label>ID do chat (opcional: use \"Detectar meu chat\")</label>"
            "<input name='chat' autocomplete='off' value='%s'>"
            "<p class='acoes'><button class='botao'>Salvar</button>"
            "<label style='display:inline'><input type='checkbox' name='desligar' value='1'> "
            "Desligar e apagar o token</label></p></form>"
            "<p class='acoes'><form method='post' action='/falhas/telegram/detectar' "
            "style='margin:0'>%s<button class='botao sec'>Detectar meu chat</button></form>"
            "<form method='post' action='/falhas/telegram/teste' style='margin:0'>%s"
            "<button class='botao sec'>Enviar teste</button></form></p></div>"
            % ("ligado" if telegram_configurado(cfg) else "desligado", _e(token_vis),
               _e(cfg.get("telegram_chat") or "-"), csrf, _e(cfg.get("telegram_chat", "")),
               csrf, csrf))
        relatorio = relatorio_suporte(db)
        corpo = ("<div class='cartao'><h2>Falhas registradas</h2>"
                 "<p class='dica'>O sistema anota aqui erros do servidor e do aplicativo, "
                 "sem CPF, senhas, nomes de fichas ou endereços. Quando algo der errado, "
                 "copie o relatório abaixo e envie na conversa de suporte para correção.</p>"
                 "<label>Relatório para o suporte</label>"
                 "<textarea id='rel' rows='12' readonly class='mono' style='font-size:12px'>%s"
                 "</textarea><p class='acoes'><button type='button' class='botao' "
                 "onclick=\"var t=document.getElementById('rel');t.select();"
                 "document.execCommand('copy');this.textContent='Copiado!'\">"
                 "Copiar relatório</button>"
                 "<form method='post' action='/falhas/resolver' style='margin:0'>%s"
                 "<button class='botao sec'>Marcar todas como resolvidas</button></form></p>"
                 "<div class='rolagem'><table><tr><th>Nº</th><th>Código</th><th>Origem</th>"
                 "<th>Versão</th><th>Falha</th><th>Vezes</th><th>Última</th></tr>%s</table>"
                 "</div></div>%s"
                 % (_e(relatorio), csrf,
                    linhas or "<tr><td colspan='7'>Nenhuma falha em aberto. 🎉</td></tr>",
                    telegram))
        self._enviar(200, self._pagina("Falhas", corpo, s, "/falhas"))

    def _g_auditoria(self, db, s, q):
        filtro = (q.get("usuario") or [""])[0].strip().lower()
        onde, args = "", []
        if filtro:
            onde, args = " WHERE usuario = ?", [filtro]
        destaque = " style='background:var(--erro-f);color:var(--erro-t)'"
        linhas = "".join(
            "<tr%s><td class='mono'>%s</td><td>%s</td><td class='mono'>%s<br><small>%s</small></td>"
            "<td>%s</td><td><small>%s</small></td></tr>" % (
                destaque if r["acao"] == "VOLUME_ANORMAL" else "",
                _e(r["ts"]), _e(r["usuario"]), _e(r["ip"]), _e(r["dispositivo"]),
                _e(r["acao"]), _e(r["alvo"]))
            for r in db.execute("SELECT * FROM auditoria%s ORDER BY id DESC LIMIT 300" % onde, args))
        # O destaque considera a soma do usuario na hora, nao cada aparelho.
        volume = ""
        for r in db.execute(
                "SELECT hora, usuario, tipo, SUM(pedidos) AS pedidos, SUM(itens) AS itens, "
                "GROUP_CONCAT(ip || ' ' || dispositivo, '; ') AS origens FROM acessos%s "
                "GROUP BY hora, usuario, tipo ORDER BY hora DESC, usuario LIMIT 200" % onde, args):
            medida, limite = LIMITES_VOLUME.get(r["tipo"], ("pedidos", 0))
            volume += ("<tr%s><td class='mono'>%sh</td><td>%s</td><td>%s</td><td>%d</td>"
                       "<td>%d</td><td><small>%s</small></td></tr>" % (
                           destaque if limite and r[medida] >= limite else "", _e(r["hora"]),
                           _e(r["usuario"]), _e(r["tipo"]), r["pedidos"], r["itens"],
                           _e(r["origens"])))
        corpo = ("<div class='cartao'><h2>Volume de acessos (por hora)</h2>"
                 "<p class='dica'>Sincronizações, listagens e fotos. Linhas destacadas passaram "
                 "do volume esperado.</p><div class='rolagem'><table><tr><th>Hora</th>"
                 "<th>Usuário</th><th>Tipo</th><th>Pedidos</th><th>Itens</th>"
                 "<th>IP / aparelho</th></tr>%s</table></div></div>"
                 "<div class='cartao'><h2>Registro de acessos (últimos 300)</h2>"
                 "<form method='get' class='acoes' style='margin-bottom:12px'>"
                 "<input name='usuario' value='%s' placeholder='Filtrar por login' "
                 "style='max-width:260px'><button class='botao peq'>Filtrar</button>"
                 "<a class='botao sec peq' href='/auditoria'>Limpar</a></form>"
                 "<div class='rolagem'><table><tr><th>Data/hora</th><th>Usuário</th><th>IP / aparelho</th>"
                 "<th>Ação</th><th>Detalhe</th></tr>%s</table></div></div>"
                 % (volume or "<tr><td colspan='6'>Nenhum registro.</td></tr>", _e(filtro),
                    linhas or "<tr><td colspan='5'>Nenhum registro.</td></tr>"))
        self._enviar(200, self._pagina("Auditoria", corpo, s, "/auditoria"))

    def _g_avisos(self, db, s):
        csrf = "<input type='hidden' name='csrf' value='%s'>" % _e(s["csrf"])
        ativos = db.execute("SELECT COUNT(*) FROM usuarios WHERE ativo = 1").fetchone()[0]
        novo = ("<div class='cartao'><h2>Novo aviso (pop-up no aplicativo)</h2>"
                "<form method='post' action='/avisos/novo'>%s"
                "<label>Título</label><input name='titulo' maxlength='%d' "
                "placeholder='Aviso do comando'>"
                "<label>Mensagem</label><textarea name='mensagem' rows='5' required "
                "maxlength='%d' placeholder='Ex.: Reunião geral amanhã às 7h no quartel.'>"
                "</textarea><p><button class='botao'>Publicar aviso</button></p>"
                "<p class='dica'>Cada policial vê o aviso em uma janela ao abrir o aplicativo "
                "e precisa tocar em <b>Ciente</b>. A confirmação fica registrada abaixo e na "
                "auditoria. Encerre o aviso quando ele não for mais necessário.</p></form></div>"
                % (csrf, LIMITE_TITULO_AVISO, LIMITE_MENSAGEM_AVISO))
        linhas = []
        for a in db.execute("SELECT * FROM avisos ORDER BY id DESC LIMIT 100").fetchall():
            cientes = db.execute("SELECT usuario, em FROM avisos_ciencia WHERE aviso_id = ? "
                                 "ORDER BY em", (a["id"],)).fetchall()
            lista = ", ".join("%s (%s)" % (_e(c["usuario"]), _e(c["em"][5:16])) for c in cientes)
            situacao = ("<span class='etq ativo'>No ar</span>" if a["ativo"]
                        else "<span class='etq inativo'>Encerrado</span>")
            botao = ("<form method='post' action='/avisos/%d/ativar'>%s"
                     "<input type='hidden' name='valor' value='%s'>"
                     "<button class='botao sec peq'>%s</button></form>"
                     % (a["id"], csrf, "0" if a["ativo"] else "1",
                        "Encerrar" if a["ativo"] else "Reativar"))
            linhas.append(
                "<tr><td><b>%s</b><br><small>%s</small><div style='white-space:pre-wrap;"
                "margin-top:6px'>%s</div></td><td>%s</td><td><b>%d</b> de %d<br>"
                "<small>%s</small></td><td>%s</td></tr>"
                % (_e(a["titulo"]), _e("%s por %s" % (a["criado_em"], a["criado_por"])),
                   _e(a["mensagem"]), situacao, len(cientes), ativos,
                   lista or "ninguém ainda", botao))
        tabela = ("<div class='cartao'><h2>Avisos publicados</h2><div class='rolagem'><table>"
                  "<tr><th>Aviso</th><th>Situação</th><th>Ciência dos policiais</th><th></th>"
                  "</tr>%s</table></div></div>"
                  % ("".join(linhas) or "<tr><td colspan='4'>Nenhum aviso publicado.</td></tr>"))
        self._enviar(200, self._pagina("Avisos", novo + tabela, s, "/avisos"))

    def _g_atualizacoes(self, db, s):
        est = estado_atualizacao()
        csrf = "<input type='hidden' name='csrf' value='%s'>" % _e(s["csrf"])
        if est.get("pedido_instalacao"):
            situacao = ("<div class='aviso novo'>Instalação solicitada. Aguarde alguns "
                        "segundos e recarregue a página. Se nada mudar em 1 minuto, rode no "
                        "terminal: <span class='mono'>sudo keeppolicial-atualizar</span></div>")
        elif est.get("baixada"):
            situacao = ("<div class='aviso novo'><b>Versão %s baixada e conferida.</b>"
                        "<form method='post' action='/atualizacoes/instalar' style='margin:10px 0 0'>"
                        "%s<button class='botao'>Instalar agora</button></form>"
                        "<p class='dica' style='margin-bottom:0'>O servidor fica fora do ar por "
                        "alguns segundos durante a reinicialização. Os dados não são alterados e "
                        "a versão anterior é guardada como cópia de segurança.</p></div>"
                        % (_e(est["baixada"]), csrf))
        else:
            situacao = "<div class='aviso ok'>O servidor está na versão mais recente conhecida.</div>"
        res = est.get("resultado_instalacao") or {}
        resultado = ""
        if res:
            resultado = ("<p><b>Última instalação:</b> %s - %s</p>"
                         % (_e(res.get("em", "")), _e(res.get("mensagem", ""))))
        erro = ("<p class='aviso erro'>Última consulta falhou: %s</p>" % _e(est["erro"])
                if est.get("erro") else "")
        notas = ("<label>Novidades da release %s</label><pre class='notas'>%s</pre>"
                 % (_e(est.get("ultima_release", "")), _e(est["notas"]))
                 if est.get("notas") else "")
        corpo = ("<div class='cartao' style='max-width:760px'><h1>Atualizações</h1>%s"
                 "<div class='linha'><div><label>Versão instalada</label><b class='mono'>%s</b>"
                 "</div><div><label>Última release no GitHub</label><b class='mono'>%s</b></div>"
                 "<div><label>Última consulta</label>%s</div></div>%s%s%s"
                 "<form method='post' action='/atualizacoes/verificar' style='margin-top:14px'>%s"
                 "<button class='botao sec'>Verificar agora</button></form>"
                 "<p class='dica'>O servidor consulta o repositório <span class='mono'>%s</span> "
                 "ao iniciar e uma vez por dia. Quando há versão nova, ela é baixada e conferida "
                 "automaticamente, mas só é instalada quando o administrador clica em "
                 "<b>Instalar agora</b>. O aplicativo dos celulares se atualiza sozinho pelo "
                 "mesmo repositório.</p></div>"
                 % (situacao, _e(VERSAO), _e(est.get("ultima_release") or "-"),
                    _e(est.get("ultima_verificacao_em") or "nunca"), erro, resultado, notas,
                    csrf, _e(REPO_GITHUB)))
        self._enviar(200, self._pagina("Atualizações", corpo, s, "/atualizacoes"))

    def _g_config(self, db, s):
        cfg = carregar_config()
        corpo = ("<div class='cartao' style='max-width:640px'><h1>Configurações</h1>"
                 "<form method='post' action='/config'>"
                 "<input type='hidden' name='csrf' value='%s'>"
                 "<label>Nome do destacamento</label><input name='nome' value='%s' required "
                 "maxlength='80'>"
                 "<label>Endereço pela internet (ex.: servidor-pm.tail1234.ts.net ou "
                 "pm-cidade.duckdns.org)</label><input name='endereco_publico' value='%s' "
                 "maxlength='120' placeholder='deixe em branco se usar só a rede local'>"
                 "<label>Duração da sessão no celular (horas)</label>"
                 "<input name='horas' type='number' min='1' max='24' step='1' value='%s'>"
                 "<p><button class='botao'>Salvar</button></p>"
                 "<p class='dica'>As mudanças valem na hora (a duração vale para os próximos "
                 "logins). Porta do servidor: %s. Código de verificação: <b class='mono'>%s</b>"
                 "</p></form></div>"
                 % (_e(s["csrf"]), _e(cfg["nome_destacamento"]), _e(cfg.get("endereco_publico")),
                    _e(int(float(cfg["horas_sessao"]))), _e(cfg["porta"]),
                    _e(codigo_verificacao())))
        self._enviar(200, self._pagina("Configurações", corpo, s, "/config"))

    def _p_telegram(self, db, s, autor):
        f = self.form
        cfg = carregar_config()
        if f.get("desligar") == "1":
            cfg.pop("telegram_token", None)
            cfg.pop("telegram_chat", None)
            salvar_config(cfg)
            auditar(db, autor, "painel", "CONFIG_TELEGRAM", "desligado")
            db.commit()
            self._avisar(s, "ok", "Envio ao Telegram desligado e token apagado.")
            return self._redirecionar("/falhas")
        token = f.get("token", "").strip()
        chat = f.get("chat", "").strip()
        if token and not TOKEN_TELEGRAM.fullmatch(token):
            raise ValueError("Token inválido. Copie o token inteiro que o @BotFather enviou "
                             "(ex.: 123456789:AAH...).")
        if chat and not CHAT_TELEGRAM.fullmatch(chat):
            raise ValueError("ID do chat inválido (só números; grupos começam com -).")
        if token:
            _telegram_api(token, "getMe")  # confere o token antes de salvar
            cfg["telegram_token"] = token
        if chat:
            cfg["telegram_chat"] = chat
        salvar_config(cfg)
        auditar(db, autor, "painel", "CONFIG_TELEGRAM",
                "token %s; chat %s" % ("novo" if token else "mantido", "definido" if chat else "-"))
        db.commit()
        self._avisar(s, "ok", "Configuração do Telegram salva.")
        self._redirecionar("/falhas")

    def _p_config(self, db, s, autor):
        f = self.form
        nome = f.get("nome", "").strip()[:80]
        publico = re.sub(r"^https?://", "", f.get("endereco_publico", "").strip()).rstrip("/")
        if not nome:
            raise ValueError("Informe o nome do destacamento.")
        if publico and not re.fullmatch(r"[A-Za-z0-9.\-]+(:\d{1,5})?", publico):
            raise ValueError("Endereço pela internet inválido. Use só o nome ou IP "
                             "(e a porta, se não for a padrão).")
        try:
            horas = int(f.get("horas", "10"))
        except ValueError:
            raise ValueError("Duração da sessão inválida.")
        if not 1 <= horas <= 24:
            raise ValueError("A duração da sessão deve ficar entre 1 e 24 horas.")
        cfg = carregar_config()
        cfg.update(nome_destacamento=nome, endereco_publico=publico, horas_sessao=horas)
        salvar_config(cfg)
        auditar(db, autor, "painel", "ALTERAR_CONFIGURACAO",
                "nome=%s; internet=%s; horas=%d" % (nome, publico or "-", horas))
        db.commit()
        self._avisar(s, "ok", "Configurações salvas.")
        self._redirecionar("/config")


class ServidorPainel(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


def iniciar_painel(cfg):
    porta = int(cfg.get("porta_painel", 8480))
    try:
        srv = ServidorPainel(("127.0.0.1", porta), HandlerPainel)
    except OSError as e:
        print("AVISO: painel de administração não iniciado na porta %d (%s)." % (porta, e))
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("Painel do administrador (só neste computador): http://127.0.0.1:%d" % porta)
    return srv


# ---------------------------------------------------------------------------
# Comandos de administracao
# ---------------------------------------------------------------------------

def cmd_gerar_certificado(forcar=False):
    preparar_dados()
    if os.path.exists(caminho(ARQ_CERT)) and not forcar:
        print("Certificado já existe. Use --forcar para gerar outro "
              "(os celulares precisarão confirmar a nova impressão digital).")
    else:
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:3072", "-sha256", "-nodes",
            "-days", "3650", "-subj", "/CN=keeppolicial/O=Keep Policial",
            "-keyout", caminho(ARQ_CHAVE), "-out", caminho(ARQ_CERT),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.chmod(caminho(ARQ_CHAVE), 0o600)
        print("Certificado gerado.")
    print("Código de verificação (o celular mostra no 1º acesso): " + codigo_verificacao())
    print("Impressão digital completa: " + impressao_digital_certificado())


def cmd_servir():
    preparar_dados()
    if not os.path.exists(caminho(ARQ_CERT)):
        cmd_gerar_certificado()
    cfg = carregar_config()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(caminho(ARQ_CERT), caminho(ARQ_CHAVE))
    db = abrir_db()
    if not db.execute("SELECT 1 FROM usuarios WHERE ativo = 1").fetchone():
        print("AVISO: nenhum usuário cadastrado. Cadastre com: usuario adicionar <login>")
    db.close()
    servidor = ServidorHTTPS((cfg["endereco"], int(cfg["porta"])), ctx)
    print("Keep Policial %s - %s" % (VERSAO, cfg["nome_destacamento"]))
    print("Ouvindo em https://%s:%s" % (cfg["endereco"], cfg["porta"]))
    print("Código de verificação (1º acesso no celular): " + codigo_verificacao())
    iniciar_painel(cfg)
    _hash_falso()  # calcula agora, para o 1o login errado nao ser mais lento que os demais
    iniciar_verificador_diario()
    iniciar_backup_automatico()

    def _excecao_em_thread(args):
        registrar_falha("servidor", "Excecao em thread %s: %s" % (
            getattr(args.thread, "name", "?"), args.exc_type.__name__),
            "".join(traceback.format_exception(args.exc_type, args.exc_value,
                                               args.exc_traceback)), "", VERSAO)
    threading.excepthook = _excecao_em_thread
    sys.stdout.flush()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrado.")


def ler_senha_nova():
    while True:
        s1 = getpass.getpass("Senha (mínimo 8 caracteres): ")
        if len(s1) < 8:
            print("Senha curta demais.")
            continue
        s2 = getpass.getpass("Repita a senha: ")
        if s1 != s2:
            print("As senhas não conferem.")
            continue
        return s1


def _cli(funcao, *args):
    try:
        return funcao(*args)
    except ValueError as e:
        raise SystemExit(str(e))


def cmd_usuario_adicionar(login, nome, admin):
    preparar_dados()
    login = _cli(validar_login, login)
    db = abrir_db()
    if db.execute("SELECT 1 FROM usuarios WHERE usuario = ?", (login,)).fetchone():
        raise SystemExit("Usuário '%s' já existe." % login)
    nome = nome or input("Nome/graduação (ex.: Sd PM Silva): ").strip() or login
    senha = ler_senha_nova()
    _cli(op_criar_usuario, db, login, nome, "admin" if admin else "usuario", senha, "console")
    print("Usuário '%s' criado%s." % (login, " como ADMINISTRADOR" if admin else ""))


def _usuario_existente(db, login):
    linha = db.execute("SELECT * FROM usuarios WHERE usuario = ?", (login.lower(),)).fetchone()
    if not linha:
        raise SystemExit("Usuário '%s' não encontrado." % login)
    return linha


def cmd_usuario_senha(login):
    preparar_dados()
    db = abrir_db()
    u = _usuario_existente(db, login)
    senha = ler_senha_nova()
    _cli(op_editar_usuario, db, u["id"], u["usuario"], u["nome"], u["papel"], senha, "console")
    print("Senha alterada. Sessões abertas desse usuário foram encerradas.")


def cmd_usuario_renomear(login, novo):
    preparar_dados()
    db = abrir_db()
    u = _usuario_existente(db, login)
    novo = _cli(op_editar_usuario, db, u["id"], novo, u["nome"], u["papel"], "", "console")
    print("Login '%s' alterado para '%s'." % (u["usuario"], novo))


def cmd_usuario_ativo(login, ativo):
    preparar_dados()
    db = abrir_db()
    u = _usuario_existente(db, login)
    _cli(op_definir_ativo, db, u["id"], ativo, "console")
    print("Usuário '%s' %s." % (u["usuario"], "ativado" if ativo else "desativado"))


def cmd_usuario_remover(login):
    preparar_dados()
    db = abrir_db()
    u = _usuario_existente(db, login)
    _cli(op_remover_usuario, db, u["id"], "console")
    print("Usuário '%s' removido." % u["usuario"])


def cmd_usuario_listar():
    preparar_dados()
    db = abrir_db()
    linhas = db.execute("SELECT * FROM usuarios ORDER BY usuario").fetchall()
    if not linhas:
        print("Nenhum usuário cadastrado.")
        return
    print("%-20s %-28s %-8s %-6s %s" % ("LOGIN", "NOME", "PAPEL", "ATIVO", "ÚLTIMO ACEITE DO TERMO"))
    for u in linhas:
        print("%-20s %-28s %-8s %-6s %s" % (u["usuario"], u["nome"][:28], u["papel"],
                                           "sim" if u["ativo"] else "não",
                                           u["termo_aceito_em"] or "-"))


def cmd_auditoria(limite, usuario=None):
    preparar_dados()
    db = abrir_db()
    sql, args = "SELECT * FROM auditoria", []
    if usuario:
        sql += " WHERE usuario = ?"
        args.append(usuario.lower())
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limite)
    for r in reversed(db.execute(sql, args).fetchall()):
        print("%s  %-16s %-15s %-20s %s" % (r["ts"], r["usuario"] or "-", r["ip"] or "-",
                                           r["acao"], r["alvo"] or ""))


def cmd_configurar(nome, porta, horas, publico=None):
    preparar_dados()
    cfg = carregar_config()
    if publico is not None:
        publico = re.sub(r"^https?://", "", publico.strip().lower()).rstrip("/").rstrip(".")
        if publico and not re.fullmatch(r"[a-z0-9.\-]+(:\d{1,5})?", publico):
            sys.exit("Endereço pela internet inválido: %s" % publico)
        cfg["endereco_publico"] = publico
    if nome:
        cfg["nome_destacamento"] = nome
    if porta:
        cfg["porta"] = porta
    if horas:
        cfg["horas_sessao"] = horas
    salvar_config(cfg)
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    print("Reinicie o servidor para aplicar (sudo systemctl restart keeppolicial).")


def fazer_backup(destino=None):
    """Gera o .tar.gz, confere o banco e o arquivo e devolve o caminho."""
    preparar_dados()
    if not destino:
        os.makedirs(caminho(DIR_BACKUPS), exist_ok=True)
        destino = caminho(DIR_BACKUPS, "keeppolicial-backup-%s.tar.gz"
                          % datetime.now().strftime("%Y%m%d-%H%M%S"))
    destino = os.path.abspath(destino)
    with tempfile.TemporaryDirectory() as tmp:
        copia = os.path.join(tmp, ARQ_DB)
        origem = abrir_db()
        alvo = sqlite3.connect(copia)
        origem.backup(alvo)
        origem.close()
        resultado = alvo.execute("PRAGMA integrity_check").fetchone()[0]
        alvo.close()
        if resultado != "ok":
            raise RuntimeError("Banco com problema de integridade: %s" % resultado)
        with tarfile.open(destino, "w:gz") as tar:
            tar.add(copia, arcname=ARQ_DB)
            tar.add(caminho(DIR_FOTOS), arcname=DIR_FOTOS)
            tar.add(caminho(ARQ_CONFIG), arcname=ARQ_CONFIG)
    os.chmod(destino, 0o600)
    with tarfile.open(destino, "r:gz") as tar:  # confere que o arquivo le ate o fim
        nomes = tar.getnames()
    if ARQ_DB not in nomes:
        raise RuntimeError("Backup incompleto: falta o banco de dados.")
    return destino


def listar_backups():
    pasta = caminho(DIR_BACKUPS)
    try:
        nomes = sorted(n for n in os.listdir(pasta)
                       if n.startswith("keeppolicial-backup-") and n.endswith(".tar.gz"))
    except FileNotFoundError:
        return []
    return [os.path.join(pasta, n) for n in nomes]


def idade_ultimo_backup_horas():
    lista = listar_backups()
    if not lista:
        return None
    return (time.time() - os.path.getmtime(lista[-1])) / 3600


def iniciar_backup_automatico():
    """Backup diario automatico; guarda os ultimos BACKUPS_GUARDADOS."""
    def laco():
        time.sleep(120)
        while True:
            try:
                idade = idade_ultimo_backup_horas()
                if idade is None or idade >= HORAS_ENTRE_BACKUPS:
                    fazer_backup()
                    for velho in listar_backups()[:-BACKUPS_GUARDADOS]:
                        os.remove(velho)
            except Exception:
                registrar_falha("backup", "Falha no backup automatico",
                                traceback.format_exc(), "", VERSAO)
            time.sleep(3600)
    threading.Thread(target=laco, daemon=True, name="backup").start()


def cmd_backup(destino):
    destino = fazer_backup(destino)
    print("Backup salvo em: " + destino)
    print("ATENÇÃO: o arquivo contém dados sigilosos. Guarde em mídia protegida.")


def cmd_falhas():
    preparar_dados()
    db = abrir_db()
    print(relatorio_suporte(db))
    db.close()


def cmd_telegram(acao):
    """Liga/testa/desliga o envio das falhas ao Telegram do desenvolvedor.

    O token e DIGITADO (nao vai na linha de comando, que fica no historico do shell, nem
    no codigo, que e publico): fica so no config.json deste servidor, com permissao 0600.
    """
    preparar_dados()
    cfg = carregar_config()
    if acao == "desligar":
        cfg.pop("telegram_token", None)
        cfg.pop("telegram_chat", None)
        salvar_config(cfg)
        print("Envio ao Telegram desligado e token apagado deste servidor.")
        return
    if acao == "testar":
        try:
            enviar_telegram("Keep Policial - teste: as falhas do servidor '%s' (versao %s) "
                            "chegarao aqui." % (cfg.get("nome_destacamento"), VERSAO), cfg)
            print("Mensagem de teste enviada. Confira o Telegram.")
        except ValueError as e:
            sys.exit("Falhou: %s" % e)
        return
    if acao == "status":
        print("Telegram: %s" % ("ligado (chat %s)" % cfg["telegram_chat"]
                                if telegram_configurado(cfg) else "desligado"))
        return
    print("Antes de continuar, mande qualquer mensagem (ex.: oi) para o seu bot no Telegram.")
    token = getpass.getpass("Cole o token do bot (não aparece na tela): ").strip()
    if not TOKEN_TELEGRAM.fullmatch(token):
        sys.exit("Token inválido. Copie o token inteiro que o @BotFather enviou.")
    try:
        bot = _telegram_api(token, "getMe")
        chats = [u.get("message", {}).get("chat", {}).get("id")
                 for u in (_telegram_api(token, "getUpdates") or [])]
    except ValueError as e:
        sys.exit("Não foi possível falar com o Telegram: %s" % e)
    chats = [c for c in chats if c is not None]
    if not chats:
        sys.exit("O bot @%s ainda não recebeu nenhuma mensagem. Mande 'oi' para ele no "
                 "Telegram e rode o comando de novo." % bot.get("username", "?"))
    cfg.update(telegram_token=token, telegram_chat=str(chats[-1]))
    salvar_config(cfg)
    db = abrir_db()
    auditar(db, "terminal", "local", "CONFIG_TELEGRAM", "ligado pelo terminal")
    db.commit()
    db.close()
    try:
        enviar_telegram("Keep Policial - servidor '%s' (versao %s) conectado. As falhas novas "
                        "chegarao aqui." % (cfg.get("nome_destacamento"), VERSAO), cfg)
        print("Pronto: bot @%s ligado; mensagem de confirmação enviada." % bot.get("username"))
    except ValueError as e:
        print("Configuração salva, mas o teste falhou: %s" % e)


def cmd_atualizacao(instalar=False):
    preparar_dados()
    est = verificar_atualizacao(forcar=True)
    print("Versão instalada: %s | última release no GitHub: %s"
          % (VERSAO, est.get("ultima_release") or "-"))
    if est.get("erro"):
        print("Falha ao consultar o GitHub: " + est["erro"])
    if not est.get("baixada"):
        print("Nenhuma atualização pendente.")
        return
    print("Versão %s baixada e conferida." % est["baixada"])
    if instalar:
        versao = _cli(op_pedir_instalacao, abrir_db(), "console")
        print("Instalação da versão %s solicitada. O servidor reinicia em instantes." % versao)
    else:
        print("Para instalar: sudo keeppolicial atualizacao --instalar")


def menu():
    opcoes = [
        ("Listar usuários", lambda: cmd_usuario_listar()),
        ("Adicionar usuário (policial)",
         lambda: cmd_usuario_adicionar(input("Login: "), "", False)),
        ("Adicionar administrador (comandante)",
         lambda: cmd_usuario_adicionar(input("Login: "), "", True)),
        ("Trocar senha de usuário", lambda: cmd_usuario_senha(input("Login: "))),
        ("Trocar login de usuário",
         lambda: cmd_usuario_renomear(input("Login atual: "), input("Novo login: "))),
        ("Desativar usuário", lambda: cmd_usuario_ativo(input("Login: "), False)),
        ("Reativar / desbloquear usuário", lambda: cmd_usuario_ativo(input("Login: "), True)),
        ("Remover usuário", lambda: cmd_usuario_remover(input("Login: "))),
        ("Ver auditoria (últimos 50 registros)", lambda: cmd_auditoria(50)),
        ("Nome do destacamento",
         lambda: cmd_configurar(input("Nome do destacamento: ").strip(), None, None)),
        ("Mostrar código de verificação do servidor", lambda: cmd_gerar_certificado()),
        ("Fazer backup", lambda: cmd_backup(None)),
        ("Verificar / instalar atualização",
         lambda: cmd_atualizacao(input("Instalar se houver versão nova? (s/N): ")
                                 .strip().lower() == "s")),
    ]
    while True:
        cfg = carregar_config() if os.path.isdir(DADOS) else CONFIG_PADRAO
        print("\n=== Keep Policial - %s ===" % cfg["nome_destacamento"])
        for i, (rotulo, _) in enumerate(opcoes, 1):
            print("%2d) %s" % (i, rotulo))
        print(" 0) Sair")
        escolha = input("Opção: ").strip()
        if escolha in ("0", ""):
            return
        try:
            opcoes[int(escolha) - 1][1]()
        except (ValueError, IndexError):
            print("Opção inválida.")
        except SystemExit as e:
            print(e)


def main():
    p = argparse.ArgumentParser(description="Keep Policial - servidor do destacamento")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("servir", help="inicia o servidor HTTPS")
    sub.add_parser("menu", help="menu interativo de administração")
    gc = sub.add_parser("gerar-certificado", help="gera o certificado TLS")
    gc.add_argument("--forcar", action="store_true")
    sub.add_parser("impressao-digital", help="mostra a impressão digital do certificado")

    pu = sub.add_parser("usuario", help="gerencia usuários")
    su = pu.add_subparsers(dest="acao", required=True)
    a = su.add_parser("adicionar")
    a.add_argument("login")
    a.add_argument("--nome", default="")
    a.add_argument("--admin", action="store_true", help="pode excluir fichas")
    for nome in ("senha", "desativar", "ativar", "remover"):
        su.add_parser(nome).add_argument("login")
    rn = su.add_parser("renomear", help="troca o login de um usuário")
    rn.add_argument("login")
    rn.add_argument("novo")
    su.add_parser("listar")

    au = sub.add_parser("auditoria", help="mostra o registro de acessos")
    au.add_argument("--limite", type=int, default=100)
    au.add_argument("--usuario")

    cf = sub.add_parser("configurar", help="altera nome do destacamento, porta etc.")
    cf.add_argument("--nome")
    cf.add_argument("--porta", type=int)
    cf.add_argument("--horas-sessao", type=float)
    cf.add_argument("--endereco-publico", help="endereço pela internet (ex.: nome.tail1234.ts.net)")

    at = sub.add_parser("atualizacao", help="consulta/baixa a versão nova no GitHub")
    at.add_argument("--instalar", action="store_true",
                    help="pede a instalação da versão baixada")

    sub.add_parser("falhas", help="relatório de falhas para enviar ao suporte")
    tg = sub.add_parser("telegram", help="envio das falhas ao Telegram do desenvolvedor")
    tg.add_argument("acao", nargs="?", default="ligar",
                    choices=["ligar", "testar", "status", "desligar"])
    bk = sub.add_parser("backup", help="gera backup .tar.gz dos dados")
    bk.add_argument("destino", nargs="?")

    args = p.parse_args()
    if args.cmd == "servir":
        cmd_servir()
    elif args.cmd == "gerar-certificado":
        cmd_gerar_certificado(args.forcar)
    elif args.cmd == "impressao-digital":
        print(impressao_digital_certificado())
        print("Código de verificação: " + codigo_verificacao())
    elif args.cmd == "usuario":
        if args.acao == "adicionar":
            cmd_usuario_adicionar(args.login, args.nome, args.admin)
        elif args.acao == "senha":
            cmd_usuario_senha(args.login)
        elif args.acao == "renomear":
            cmd_usuario_renomear(args.login, args.novo)
        elif args.acao == "desativar":
            cmd_usuario_ativo(args.login, False)
        elif args.acao == "ativar":
            cmd_usuario_ativo(args.login, True)
        elif args.acao == "remover":
            cmd_usuario_remover(args.login)
        elif args.acao == "listar":
            cmd_usuario_listar()
    elif args.cmd == "auditoria":
        cmd_auditoria(args.limite, args.usuario)
    elif args.cmd == "configurar":
        cmd_configurar(args.nome, args.porta, args.horas_sessao, args.endereco_publico)
    elif args.cmd == "falhas":
        cmd_falhas()
    elif args.cmd == "telegram":
        cmd_telegram(args.acao)
    elif args.cmd == "backup":
        cmd_backup(args.destino)
    elif args.cmd == "atualizacao":
        cmd_atualizacao(args.instalar)
    else:
        menu()


if __name__ == "__main__":
    main()
