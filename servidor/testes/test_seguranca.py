import sqlite3
import unittest

from base import JPEG, SENHA, CasoServidor, ks


class Auditoria(CasoServidor):
    def test_sincronizacao_registrada_e_agregada(self):
        t = self.token("sd.um")
        self.criar_ficha(t)
        for _ in range(5):
            st, r = self.pedir("GET", "/api/sync", token=t, cab={"X-Keep-Dispositivo": "Moto G"})
            self.assertEqual(st, 200)
        self.assertEqual(len(self.auditoria("SINCRONIZAR")), 1)
        self.assertEqual(self.auditoria("SINCRONIZAR")[0]["dispositivo"], "Moto G")
        linha = self.db.execute("SELECT * FROM acessos WHERE tipo='SINCRONIZAR'").fetchone()
        self.assertEqual((linha["pedidos"], linha["itens"], linha["usuario"]), (5, 5, "sd.um"))
        # cinco cargas completas na mesma hora: passa do limite (3)
        self.assertEqual(len(self.auditoria("VOLUME_ANORMAL")), 1)

    def test_sincronizacao_vazia_nao_registra(self):
        t = self.token("sd.um")
        self.pedir("GET", "/api/sync?apos=2999-01-01+00%3A00%3A00%7C", token=t)
        self.assertEqual(self.auditoria("SINCRONIZAR"), [])

    def test_listagem_e_foto(self):
        t = self.token("sd.um")
        sid = self.criar_ficha(t)["id"]
        fid = self.pedir("POST", "/api/suspeitos/%s/fotos" % sid, JPEG, t)[1]["id"]
        for _ in range(3):
            self.assertEqual(self.pedir("GET", "/api/suspeitos", token=t)[0], 200)
            self.assertEqual(self.pedir("GET", "/api/fotos/" + fid, token=t), (200, JPEG))
        self.assertEqual(len(self.auditoria("LISTAR_FICHAS")), 1)
        self.assertEqual(len(self.auditoria("VER_FOTO")), 1)

    def test_aparelho_inventado_nao_inunda(self):
        t = self.token("sd.um")
        for i in range(40):
            self.pedir("GET", "/api/suspeitos", token=t, cab={"X-Keep-Dispositivo": "falso %d" % i})
        self.assertEqual(len(self.auditoria("LISTAR_FICHAS")), ks.MAX_ORIGENS_HORA + 1)

    def test_volume_anormal_destacado(self):
        ks.LIMITES_VOLUME["LISTAR_FICHAS"] = ("pedidos", 4)
        self.addCleanup(ks.LIMITES_VOLUME.__setitem__, "LISTAR_FICHAS", ("pedidos", 200))
        t = self.token("sd.um")
        for _ in range(17):
            self.pedir("GET", "/api/suspeitos", token=t)
        self.assertEqual(len(self.auditoria("VOLUME_ANORMAL")), 3)  # 4, 8 e 16
        cookie = self.entrar_painel()
        self.assertIn("Volume anormal", self.web("GET", "/", cookie=cookie)[1])
        pagina = self.web("GET", "/auditoria", cookie=cookie)[1]
        self.assertIn("var(--erro-f)", pagina)

    def test_contagem_nao_diminui(self):
        self.pedir("GET", "/api/suspeitos", token=self.token("sd.um"))
        for sql in ("UPDATE acessos SET pedidos=0", "DELETE FROM acessos"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(sql)

    def test_origem_dos_colegas_so_para_admin(self):
        t1, t2 = self.token("sd.um"), self.token("sd.dois", ip="10.0.0.2")
        sid = self.criar_ficha(t1)["id"]
        self.pedir("GET", "/api/suspeitos/" + sid, token=t2, ip="10.0.0.2",
                   cab={"X-Keep-Dispositivo": "Aparelho Dois"})

        def ver(token):
            itens = self.pedir("GET", "/api/suspeitos/%s/historico" % sid, token=token)[1]["historico"]
            return {i["usuario"]: (i["ip"], i["dispositivo"]) for i in itens}

        self.assertEqual(ver(t1)["sd.dois"], ("", ""))
        self.assertEqual(ver(t1)["sd.um"][0], "10.0.0.1")
        self.assertEqual(ver(self.token("cmt"))["sd.dois"], ("10.0.0.2", "Aparelho Dois"))


class Revogacao(CasoServidor):
    def revogado(self, resposta):
        status, r = resposta
        self.assertEqual((status, r.get("codigo")), (401, "acesso_revogado"), r)

    def comum(self, resposta):
        status, r = resposta
        self.assertEqual(status, 401)
        self.assertNotIn("codigo", r)

    def test_desativado(self):
        t = self.token("sd.um")
        ks.op_definir_ativo(self.db, self.uid("sd.um"), False, "cmt")
        self.revogado(self.pedir("GET", "/api/eu", token=t))
        self.revogado(self.login("sd.um"))
        self.comum(self.login("sd.um", "senha-errada-9"))
        ks.op_definir_ativo(self.db, self.uid("sd.um"), True, "cmt")
        self.comum(self.pedir("GET", "/api/eu", token=t))
        self.token("sd.um")

    def test_excluido_e_id_reaproveitado(self):
        t = self.token("sd.dois")
        ks.op_remover_usuario(self.db, self.uid("sd.dois"), "cmt")
        ks.op_criar_usuario(self.db, "sd.novo", "Novo", "usuario", SENHA, "cmt")  # reusa o id
        self.revogado(self.pedir("GET", "/api/eu", token=t))
        self.revogado(self.login("sd.dois"))
        self.comum(self.login("sd.dois", "senha-errada-9"))

    def test_login_recriado_nao_herda(self):
        ks.op_remover_usuario(self.db, self.uid("sd.dois"), "cmt")
        ks.op_criar_usuario(self.db, "sd.dois", "Outro", "usuario", "outra-senha-2", "cmt")
        self.comum(self.login("sd.dois"))

    def test_senha_trocada_e_depois_desativado(self):
        t = self.token("sd.um")
        ks.op_editar_usuario(self.db, self.uid("sd.um"), "sd.um", "Sd", "usuario",
                             "outra-senha-2", "cmt")
        self.comum(self.pedir("GET", "/api/eu", token=t))
        ks.op_definir_ativo(self.db, self.uid("sd.um"), False, "cmt")
        self.revogado(self.pedir("GET", "/api/eu", token=t))

    def test_token_vencido_de_desativado(self):
        t = self.token("sd.um")
        self.db.execute("UPDATE sessoes SET expira=1")
        self.db.commit()
        self.comum(self.pedir("GET", "/api/eu", token=t))
        self.db.execute("UPDATE usuarios SET ativo=0 WHERE usuario='sd.um'")
        self.db.commit()
        self.revogado(self.pedir("GET", "/api/eu", token=t))

    def test_token_desconhecido(self):
        self.comum(self.pedir("GET", "/api/eu", token="inventado"))


class Bloqueio(CasoServidor):
    def errar(self, usuario, ip, vezes):
        return [self.login(usuario, "senha-errada-9", ip=ip) for _ in range(vezes)]

    def test_por_usuario_e_ip_igual_para_inexistente(self):
        real = self.errar("sd.um", "198.51.100.1", 7)
        falso = self.errar("nao.existe", "198.51.100.2", 7)
        self.assertEqual(real, falso)
        self.assertEqual([s for s, _ in real], [401] * 5 + [429] * 2)
        self.assertEqual(self.login("sd.um", ip="198.51.100.1")[0], 429)
        self.assertEqual(self.login("sd.um", ip="203.0.113.9")[0], 200)

    def test_ipv6_vale_o_bloco(self):
        self.errar("sd.um", "2001:db8:1:2::1", 5)
        self.assertEqual(self.login("sd.um", ip="2001:db8:1:2::ffff")[0], 429)

    def test_teto_global_contra_distribuida(self):
        self.token("sd.um", ip="203.0.113.9")  # aparelho conhecido
        for usuario, rede in (("sd.um", 1), ("nao.existe", 2)):
            for i in range(ks.TETO_FALHAS_USUARIO):
                self.assertEqual(self.login(usuario, "errada-000",
                                            ip="10.%d.0.%d" % (rede, i + 1))[0], 401)
            self.assertEqual(self.login(usuario, ip="10.9.9.%d" % rede)[0], 429)
        self.assertEqual(self.login("sd.um", ip="203.0.113.9")[0], 200)
        cookie = self.entrar_painel()
        self.assertIn("Tentativas bloqueadas", self.web("GET", "/", cookie=cookie)[1])
        ks.op_definir_ativo(self.db, self.uid("sd.um"), True, "cmt")  # "Desbloquear"
        self.assertEqual(self.login("sd.um", ip="10.9.9.9")[0], 200)

    def test_cabecalho_http_nao_muda_o_ip(self):
        for i in range(5):
            self.pedir("POST", "/api/login", {"usuario": "sd.um", "senha": "errada-000",
                                              "aceite_termo": True},
                       cab={"X-Forwarded-For": "203.0.113.%d" % i})
        self.assertEqual(self.login("sd.um")[0], 429)

    def test_troca_de_senha_derruba_painel(self):
        cookie = self.entrar_painel()
        outro = self.entrar_painel()
        ks.op_editar_usuario(self.db, self.uid("cmt"), "cmt", "Cap", "admin",
                             "outra-senha-2", "console")  # como pelo terminal
        for c in (cookie, outro):
            self.assertNotIn("Policiais cadastrados", self.web("GET", "/", cookie=c)[1])

    def test_admin_troca_a_propria_senha_no_painel(self):
        cookie, outro = self.entrar_painel(), self.entrar_painel()
        csrf = ks._sessoes_painel[cookie.split("=", 1)[1]]["csrf"]
        self.web("POST", "/usuarios/%d" % self.uid("cmt"),
                 {"csrf": csrf, "login": "cmt", "nome": "Cap", "papel": "admin",
                  "senha": "outra-senha-2", "senha2": "outra-senha-2"}, cookie)
        self.assertIn("Policiais cadastrados", self.web("GET", "/", cookie=cookie)[1])
        self.assertNotIn("Policiais cadastrados", self.web("GET", "/", cookie=outro)[1])


class Versoes(CasoServidor):
    def test_versao_anterior_completa(self):
        t = self.token("sd.um")
        texto = "<script>alert(1)</script> " + "x" * 150
        ficha = self.criar_ficha(t, observacoes=texto, passagens=[{"reds": "R1", "descricao": "d"}])
        rota = "/api/suspeitos/" + ficha["id"]
        st, r = self.pedir("PUT", rota, {"nome": "Novo Nome", "base_atualizado_em": "2000"}, t)
        self.assertEqual((st, r["conflito"]), (200, True))
        v = self.db.execute("SELECT * FROM versoes_ficha").fetchone()
        self.assertIn(texto, v["dados"])
        self.assertIn('"reds": "R1"', v["dados"])
        self.assertEqual(v["conflito"], 1)
        url = "/fichas/%s/versoes" % ficha["id"]
        self.assertNotIn(texto, self.web("GET", url)[1])  # sem sessao
        cookie = self.entrar_painel()
        self.assertIn("nº %d" % v["id"], self.web("GET", url, cookie=cookie)[1])
        pagina = self.web("GET", "%s/%d" % (url, v["id"]), cookie=cookie)[1]
        self.assertIn("&lt;script&gt;alert(1)", pagina)
        self.assertNotIn("<script>alert(1)", pagina)
        self.pedir("DELETE", rota, token=self.token("cmt"))
        self.assertEqual(self.web("GET", "%s/%d" % (url, v["id"]), cookie=cookie)[0], 200)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM versoes_ficha")

    def test_banco_sem_as_tabelas_novas(self):
        t = self.token("sd.um")
        sid = self.criar_ficha(t)["id"]
        for tabela in ("versoes_ficha", "acessos", "tentativas", "ips_confiaveis",
                       "tokens_revogados", "usuarios_removidos"):
            self.db.execute("DROP TABLE " + tabela)
        self.db.commit()
        ks.preparar_dados()
        ks.preparar_dados()  # repetir nao atrapalha
        self.assertEqual(self.pedir("PUT", "/api/suspeitos/" + sid, {"nome": "B"}, t)[0], 200)


class Fotos(CasoServidor):
    def test_idempotente(self):
        t = self.token("sd.um")
        sid = self.criar_ficha(t)["id"]
        rota = "/api/suspeitos/%s/fotos" % sid
        cab = {"X-Foto-Id": "a" * 32}
        self.assertEqual(self.pedir("POST", rota, JPEG, t, cab=cab), (201, {"id": "a" * 32}))
        self.assertEqual(self.pedir("POST", rota, JPEG, t, cab=cab), (200, {"id": "a" * 32}))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM fotos").fetchone()[0], 1)
        outra = self.criar_ficha(t)["id"]
        self.assertEqual(self.pedir("POST", "/api/suspeitos/%s/fotos" % outra, JPEG, t,
                                    cab=cab)[0], 409)
        for ruim in ("../../x", "A" * 32, "a" * 31, ""):
            self.assertEqual(self.pedir("POST", rota, JPEG, t, cab={"X-Foto-Id": ruim})[0], 400)
        # reenvio atrasado depois de excluida nao recria
        self.pedir("DELETE", "/api/fotos/" + "a" * 32, token=t)
        self.assertEqual(self.pedir("POST", rota, JPEG, t, cab=cab)[0], 200)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM fotos").fetchone()[0], 0)

    def test_reenvio_com_ficha_cheia(self):
        t = self.token("sd.um")
        sid = self.criar_ficha(t)["id"]
        rota = "/api/suspeitos/%s/fotos" % sid
        for i in range(ks.MAX_FOTOS):
            self.assertEqual(self.pedir("POST", rota, JPEG, t, cab={"X-Foto-Id": "%032x" % i})[0], 201)
        self.assertEqual(self.pedir("POST", rota, JPEG, t, cab={"X-Foto-Id": "%032x" % 0})[0], 200)
        self.assertEqual(self.pedir("POST", rota, JPEG, t)[0], 400)

    def test_sem_cabecalho(self):
        t = self.token("sd.um")
        rota = "/api/suspeitos/%s/fotos" % self.criar_ficha(t)["id"]
        a, b = self.pedir("POST", rota, JPEG, t), self.pedir("POST", rota, JPEG, t)
        self.assertEqual((a[0], b[0]), (201, 201))
        self.assertNotEqual(a[1]["id"], b[1]["id"])


if __name__ == "__main__":
    unittest.main()
