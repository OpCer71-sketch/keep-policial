"""Apoio aos testes: servidor real em 127.0.0.1 com dados ficticios numa pasta temporaria.

Uso (Linux/WSL, precisa do openssl):  python3 -m unittest discover -s servidor/testes -v
"""
import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import urlencode

PASTA_SERVIDOR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PASTA_SERVIDOR)
sys.dont_write_bytecode = True

import keep_servidor as ks  # noqa: E402

SENHA = "senha-ficticia-1"
JPEG = b"\xff\xd8\xff" + b"0" * 100
_CERT = None


def certificado():
    global _CERT
    if _CERT is None:
        pasta = tempfile.mkdtemp()
        _CERT = (os.path.join(pasta, "c.pem"), os.path.join(pasta, "k.pem"))
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=teste", "-out", _CERT[0], "-keyout", _CERT[1]],
                       check=True, capture_output=True)
    return _CERT


@unittest.skipUnless(shutil.which("openssl"), "precisa do openssl")
class CasoServidor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for nome, valor in (("DADOS", self.tmp), ("ITERACOES_PBKDF2", 1000), ("_HASH_FALSO", None)):
            p = mock.patch.object(ks, nome, valor)
            p.start()
            self.addCleanup(p.stop)
        # a espera de 1 s apos senha errada so atrasaria os testes
        p = mock.patch.object(ks.time, "sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)
        ks._falhas_ip.clear()
        ks._sessoes_painel.clear()
        for classe in (ks.Handler, ks.HandlerPainel):
            p = mock.patch.object(classe, "log_message", lambda *a: None)
            p.start()
            self.addCleanup(p.stop)
        ks.preparar_dados()
        for nome in ("ARQ_CERT", "ARQ_CHAVE"):
            shutil.copy(certificado()[nome == "ARQ_CHAVE"], ks.caminho(getattr(ks, nome)))
        self.db = ks.abrir_db()
        self.addCleanup(self.db.close)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*certificado())
        self.api = ks.ServidorHTTPS(("127.0.0.1", 0), ctx)
        self.painel = ks.ServidorPainel(("127.0.0.1", 0), ks.HandlerPainel)
        for srv in (self.api, self.painel):
            threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
        ks.op_criar_usuario(self.db, "cmt", "Cap Ficticio", "admin", SENHA, "teste")
        ks.op_criar_usuario(self.db, "sd.um", "Sd Um", "usuario", SENHA, "teste")
        ks.op_criar_usuario(self.db, "sd.dois", "Sd Dois", "usuario", SENHA, "teste")

    # -- API --------------------------------------------------------------

    def pedir(self, metodo, rota, corpo=None, token=None, ip="10.0.0.1", cab=None):
        bruto = socket.create_connection(("127.0.0.1", self.api.server_address[1]), timeout=10)
        # Mesmo caminho do Tailscale Funnel: PROXY protocol antes do TLS.
        bruto.sendall(("PROXY %s %s 127.0.0.1 1000 8443\r\n"
                       % ("TCP6" if ":" in ip else "TCP4", ip)).encode())
        ctx = ssl._create_unverified_context()
        c = http.client.HTTPSConnection("127.0.0.1", context=ctx)
        c.sock = ctx.wrap_socket(bruto)
        cab = dict(cab or {})
        if token:
            cab["Authorization"] = "Bearer " + token
        if isinstance(corpo, dict):
            corpo = json.dumps(corpo).encode()
        try:
            c.request(metodo, rota, body=corpo, headers=cab)
            r = c.getresponse()
            dados = r.read()
            if r.getheader("Content-Type", "").startswith("application/json"):
                dados = json.loads(dados)
            return r.status, dados
        finally:
            c.close()

    def login(self, usuario, senha=SENHA, ip="10.0.0.1"):
        return self.pedir("POST", "/api/login",
                          {"usuario": usuario, "senha": senha, "aceite_termo": True}, ip=ip)

    def token(self, usuario, ip="10.0.0.1"):
        status, r = self.login(usuario, ip=ip)
        self.assertEqual(status, 200, r)
        return r["token"]

    def criar_ficha(self, token, **campos):
        campos.setdefault("nome", "Fulano Ficticio")
        status, r = self.pedir("POST", "/api/suspeitos", campos, token)
        self.assertEqual(status, 201, r)
        return r

    def uid(self, usuario):
        return self.db.execute("SELECT id FROM usuarios WHERE usuario=?", (usuario,)).fetchone()[0]

    def auditoria(self, acao):
        return self.db.execute("SELECT * FROM auditoria WHERE acao=? ORDER BY id",
                               (acao,)).fetchall()

    # -- painel -----------------------------------------------------------

    def web(self, metodo, rota, form=None, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.painel.server_address[1], timeout=10)
        cab = {"Cookie": cookie} if cookie else {}
        corpo = urlencode(form) if form is not None else None
        try:
            c.request(metodo, rota, body=corpo, headers=cab)
            r = c.getresponse()
            return r.status, r.read().decode(), r.getheader("Set-Cookie")
        finally:
            c.close()

    def entrar_painel(self, senha=SENHA):
        status, _, cookie = self.web("POST", "/entrar", {"usuario": "cmt", "senha": senha})
        self.assertEqual(status, 303)
        return cookie.split(";")[0]
