"""Roda o atualizar-servidor.sh numa area de mentira (sem root, sem systemd).

O script e copiado com os caminhos trocados; "id" e "systemctl" sao substitutos, e um
servidor HTTPS de teste responde /api/info com a versao do arquivo "instalado".
"""
import getpass
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from base import PASTA_SERVIDOR, certificado, ks


def programa(versao, extra=""):
    return ('VERSAO = "%s"\n%sdef cmd_servir():\n    pass\n' % (versao, extra)).encode()


def ler(caminho):
    with open(caminho, "rb") as f:
        return f.read()


def gravar(caminho, dados):
    with open(caminho, "wb") as f:
        f.write(dados)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash") and shutil.which("openssl"),
                     "precisa de Linux, bash e openssl")
class Atualizador(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        p = self.p = lambda *a: os.path.join(self.tmp, *a)
        for pasta in ("app", "dados/atualizacao", "bin", "fora"):
            os.makedirs(p(pasta))
        self.atual = p("app", "keep_servidor.py")
        gravar(self.atual, programa("3.4.0"))
        self.chave = p("chave.pem")
        self.openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", self.chave)
        self.openssl("ec", "-in", self.chave, "-pubout", "-out",
                     p("app", "chave-publica-release.pem"))
        gravar(p("bin", "id"), b"#!/bin/sh\necho 0\n")
        gravar(p("bin", "systemctl"), b'#!/bin/sh\ncase "$1" in show) echo 100 ;; esac\nexit 0\n')
        for nome in ("id", "systemctl"):
            os.chmod(p("bin", nome), 0o755)

        atual = self.atual

        class Info(BaseHTTPRequestHandler):
            def do_GET(self):
                codigo = ler(atual).decode()
                corpo = json.dumps({"versao": re.search(r'VERSAO = "(.*)"', codigo).group(1)})
                self.send_response(500 if "QUEBRADO" in codigo else 200)
                self.send_header("Content-Length", str(len(corpo)))
                self.end_headers()
                self.wfile.write(corpo.encode())

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Info)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*certificado())
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        gravar(p("dados", "config.json"),
               json.dumps({"porta": srv.server_address[1], "endereco": "0.0.0.0"}).encode())

        script = ler(os.path.join(PASTA_SERVIDOR, "atualizar-servidor.sh")).decode()
        for nome, valor in (("DIR_APP", p("app")), ("DIR_DADOS", p("dados")),
                            ("USUARIO_SVC", getpass.getuser()), ("TENTATIVAS_SAUDE", "6"),
                            ("SAUDE_SEGUIDAS", "3"), ("ESPERA_SAUDE", "0.05")):
            script, n = re.subn(r"(?m)^%s=.*$" % nome, "%s=%s" % (nome, valor), script)
            self.assertEqual(n, 1, nome)
        gravar(p("atualizar.sh"), script.encode())

    def openssl(self, *args):
        subprocess.run(("openssl",) + args, check=True, capture_output=True)

    def a(self, nome):
        return self.p("dados", "atualizacao", nome)

    def baixado(self, versao="3.5.0", extra=""):
        dados = programa(versao, extra)
        gravar(self.a("keep_servidor.py"), dados)
        gravar(self.a("SHA256SUMS"),
               ("%s  keep_servidor.py\n" % hashlib.sha256(dados).hexdigest()).encode())
        self.openssl("dgst", "-sha256", "-sign", self.chave, "-out", self.a("SHA256SUMS.sig"),
                     self.a("SHA256SUMS"))
        gravar(self.a("INSTALAR"),
               json.dumps({"sha256": hashlib.sha256(dados).hexdigest()}).encode())
        return dados

    def rodar(self):
        env = dict(os.environ, PATH=self.p("bin") + os.pathsep + os.environ["PATH"])
        r = subprocess.run(["bash", self.p("atualizar.sh")], env=env, capture_output=True,
                           text=True, timeout=120, stdin=subprocess.DEVNULL)
        self.assertEqual([n for n in os.listdir(self.p("app")) if n.startswith(".novo")], [])
        return r

    def resultado(self):
        return json.loads(ler(self.a("resultado.json")))

    def recusado(self, trecho):
        r = self.rodar()
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertEqual(ler(self.atual), programa("3.4.0"))
        self.assertIn(trecho, self.resultado()["mensagem"])
        self.assertFalse(os.path.exists(self.a("INSTALAR")))

    def test_instala(self):
        novo = self.baixado()
        r = self.rodar()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(ler(self.atual), novo)
        self.assertEqual(self.resultado()["situacao"], "ok")
        self.assertEqual(os.stat(self.a("resultado.json")).st_mode & 0o777, 0o600)

    def test_arquivo_trocado_com_pedido_coerente(self):
        self.baixado()
        falso = programa("9.0.0", "MALICIOSO = 1\n")
        gravar(self.a("keep_servidor.py"), falso)
        gravar(self.a("INSTALAR"),
               json.dumps({"sha256": hashlib.sha256(falso).hexdigest()}).encode())
        self.recusado("SHA-256")

    def test_assinatura_de_outra_chave(self):
        self.chave = self.p("outra.pem")
        self.openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", self.chave)
        self.baixado()
        self.recusado("Assinatura")

    def test_downgrade(self):
        self.baixado("3.3.0")
        self.recusado("não é mais nova")

    def test_entrada_que_e_link(self):
        self.baixado()
        os.rename(self.a("keep_servidor.py"), self.p("fora", "x.py"))
        os.symlink(self.p("fora", "x.py"), self.a("keep_servidor.py"))
        self.recusado("ausentes ou inválidos")

    def test_resultado_que_e_link_nao_e_seguido(self):
        alvo = self.p("fora", "senhas")
        gravar(alvo, b"intacto")
        os.chmod(alvo, 0o644)
        os.symlink(alvo, self.a("resultado.json"))
        self.baixado()
        self.assertEqual(self.rodar().returncode, 0)
        self.assertEqual(ler(alvo), b"intacto")
        self.assertEqual(os.stat(alvo).st_mode & 0o777, 0o644)
        self.assertFalse(os.path.islink(self.a("resultado.json")))

    def test_pasta_que_e_link(self):
        self.baixado()
        os.rename(self.p("dados", "atualizacao"), self.p("fora", "a"))
        os.symlink(self.p("fora", "a"), self.p("dados", "atualizacao"))
        self.assertNotEqual(self.rodar().returncode, 0)
        self.assertEqual(ler(self.atual), programa("3.4.0"))
        self.assertFalse(os.path.lexists(self.p("dados", "atualizacao")))  # so o link saiu
        self.assertNotIn("resultado.json", os.listdir(self.p("fora", "a")))

    def test_versao_que_nao_responde_volta_atras(self):
        self.baixado(extra="# QUEBRADO\n")
        self.assertNotEqual(self.rodar().returncode, 0)
        self.assertEqual(ler(self.atual), programa("3.4.0"))
        self.assertIn("restaurada", self.resultado()["mensagem"])

    def test_download_do_servidor_ate_a_instalacao(self):
        """O que o keep_servidor.py guarda e exatamente o que o script aceita."""
        dados = programa("99.0.0")
        somas = ("%s  keep_servidor.py\n" % hashlib.sha256(dados).hexdigest()).encode()
        gravar(self.p("somas"), somas)
        self.openssl("dgst", "-sha256", "-sign", self.chave, "-out", self.p("sig"), self.p("somas"))
        release = {"tag_name": "v99.0.0",
                   "assets": [{"name": n, "browser_download_url": n}
                              for n in ("keep_servidor.py", "SHA256SUMS", "SHA256SUMS.sig")]}
        arquivos = {ks.URL_RELEASE: json.dumps(release).encode(), "keep_servidor.py": dados,
                    "SHA256SUMS": somas, "SHA256SUMS.sig": ler(self.p("sig"))}
        publica = ler(self.p("app", "chave-publica-release.pem")).decode()
        with mock.patch.object(ks, "DADOS", self.p("dados")), \
                mock.patch.object(ks, "CHAVE_PUBLICA_RELEASE", publica), \
                mock.patch.object(ks, "_baixar", lambda url, *a: arquivos[url]):
            # baixado por um servidor antigo (sem SHA256SUMS): baixa de novo
            gravar(self.a("keep_servidor.py"), dados)
            gravar(self.a("estado.json"), json.dumps(
                {"baixada": "99.0.0", "sha256": hashlib.sha256(dados).hexdigest()}).encode())
            self.assertEqual(ks.verificar_atualizacao(forcar=True)["baixada"], "99.0.0")
            ks.preparar_dados()
            db = ks.abrir_db()
            ks.op_pedir_instalacao(db, "teste")
            db.close()
        r = self.rodar()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(ler(self.atual), dados)


class Chaves(unittest.TestCase):
    def test_mesma_chave_publica_em_todo_lugar(self):
        def bloco(nome):
            texto = ler(os.path.join(PASTA_SERVIDOR, nome)).decode()
            return re.search(r"-----BEGIN PUBLIC KEY-----.*?-----END PUBLIC KEY-----", texto,
                             re.S).group(0)

        pem = bloco("chave-publica-release.pem")
        self.assertEqual(bloco("instalar.sh"), pem)
        self.assertEqual(bloco("keep_servidor.py"), pem)


if __name__ == "__main__":
    unittest.main()
