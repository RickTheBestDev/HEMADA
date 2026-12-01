# Arquivo: tests/test_autenticacao_e_isolamento.py
"""
Testes automatizados de Autenticação, Sessões HttpOnly, Isolamento por Usuário
e Migração Segura do SQLite no sistema HEMADA.
Utiliza banco SQLite temporário isolado, objetos Request/Response do Starlette
e verificação das dependências registradas nas rotas FastAPI.
"""

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from http.cookies import SimpleCookie
from unittest.mock import MagicMock, patch

import pymupdf
from fastapi import HTTPException, UploadFile
from fastapi.routing import APIRoute
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request
from starlette.responses import Response

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.auth import obter_usuario_atual
from app.database import Usuario, garantir_migracoes_seguras
from app.main import app
from app.route.auth import (
    CadastroRequest,
    LoginRequest,
    cadastrar_usuario,
    login_usuario,
    logout_usuario,
    obter_perfil_atual,
)
from app.route.chat import PerguntaChat, fazer_pergunta
from app.route.historico import (
    apagar_historico,
    excluir_documento,
    listar_historico,
    obter_documento,
)
from app.route.upload import processar_pdf


class SessaoClienteSimulada:
    """Simula o armazenamento de cookies HttpOnly do navegador entre requisições."""

    def __init__(self):
        self.cookies: dict[str, str] = {}

    def criar_request(self, metodo: str = "GET", caminho: str = "/",
                      cookies_override: dict[str, str] | None = None) -> Request:
        cookies_usar = cookies_override if cookies_override is not None else self.cookies
        headers = []
        if cookies_usar:
            cookie_str = "; ".join(f"{k}={v}" for k, v in cookies_usar.items())
            headers.append((b"cookie", cookie_str.encode("utf-8")))
        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": metodo,
            "path": caminho,
            "headers": headers,
            "query_string": b"",
        }
        return Request(scope)

    def aplicar_set_cookies(self, response: Response) -> list[str]:
        set_cookies = response.headers.getlist("set-cookie")
        for sc in set_cookies:
            parser = SimpleCookie()
            parser.load(sc)
            for nome, morsel in parser.items():
                if morsel["max-age"] == "0" or morsel.value == "":
                    self.cookies.pop(nome, None)
                else:
                    self.cookies[nome] = morsel.value
        return set_cookies


class TestAutenticacaoEIsolamento(unittest.TestCase):
    """Testa cadastro, login, sessão persistente, logout, proteção de rotas e isolamento."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="hemada_test_")
        self.db_path = os.path.join(self.temp_dir, "teste.db")
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False}
        )
        garantir_migracoes_seguras(self.engine)
        self.SessionTeste = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        self.patchers = [
            patch("app.auth.SessionLocal", self.SessionTeste),
            patch("app.route.auth.SessionLocal", self.SessionTeste),
            patch("app.route.historico.SessionLocal", self.SessionTeste),
            patch("app.route.upload.SessionLocal", self.SessionTeste),
            patch("app.route.chat.SessionLocal", self.SessionTeste),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        self.engine.dispose()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _criar_pdf_upload(self, nome: str, texto: str) -> UploadFile:
        doc = pymupdf.open()
        pagina = doc.new_page()
        pagina.insert_text((50, 72), texto)
        dados = doc.tobytes()
        doc.close()
        return UploadFile(filename=nome, file=io.BytesIO(dados))

    def _cadastrar_e_logar(self, sessao: SessaoClienteSimulada, nome: str, email: str, senha: str = "Senha@123"):
        cadastrar_usuario(CadastroRequest(
            nome=nome,
            email=email,
            senha=senha,
            confirmar_senha=senha,
        ))
        resp = Response()
        resultado = login_usuario(LoginRequest(email=email, senha=senha), resp)
        sessao.aplicar_set_cookies(resp)
        return resultado["usuario"], resp

    # 1. Cadastro válido com hash seguro
    def test_01_cadastro_valido_com_hash_seguro(self):
        resultado = cadastrar_usuario(CadastroRequest(
            nome="Henrique Silva",
            email="Henrique@Exemplo.com",
            senha="Segredo123",
            confirmar_senha="Segredo123",
        ))
        self.assertEqual(resultado["usuario"]["email"], "henrique@exemplo.com")

        banco = self.SessionTeste()
        try:
            usuario_db = banco.query(Usuario).filter(Usuario.email == "henrique@exemplo.com").first()
            self.assertIsNotNone(usuario_db)
            self.assertNotEqual(usuario_db.senha_hash, "Segredo123")
            self.assertTrue(usuario_db.senha_hash.startswith("pbkdf2_sha256$"))
        finally:
            banco.close()

    # 2. Bloqueio de e-mail duplicado
    def test_02_cadastro_email_duplicado(self):
        dados = CadastroRequest(
            nome="Maria Souza",
            email="maria@hemada.com",
            senha="Senha123",
            confirmar_senha="Senha123",
        )
        cadastrar_usuario(dados)

        with self.assertRaises(HTTPException) as ctx:
            cadastrar_usuario(dados)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("e-mail", ctx.exception.detail.lower())

    # 3. Validação de campos inválidos no cadastro
    def test_03_cadastro_campos_invalidos(self):
        casos = [
            CadastroRequest(nome="Ab", email="ok@teste.com", senha="Senha123", confirmar_senha="Senha123"),
            CadastroRequest(nome="Nome Valido", email="email_invalido", senha="Senha123", confirmar_senha="Senha123"),
            CadastroRequest(nome="Nome Valido", email="ok@teste.com", senha="123", confirmar_senha="123"),
            CadastroRequest(nome="Nome Valido", email="ok@teste.com", senha="Senha123", confirmar_senha="OutraSenha"),
        ]
        for caso in casos:
            with self.assertRaises(HTTPException) as ctx:
                cadastrar_usuario(caso)
            self.assertEqual(ctx.exception.status_code, 400)

    # 4. Login válido com cookie HttpOnly
    def test_04_login_valido_define_cookie_httponly(self):
        sessao = SessaoClienteSimulada()
        usuario, resp = self._cadastrar_e_logar(sessao, "Davi Oliveira", "davi@hemada.com", "MinhaSenha123")

        self.assertEqual(usuario["email"], "davi@hemada.com")
        self.assertIn("hemada_session", sessao.cookies)
        set_cookie_header = " ".join(resp.headers.getlist("set-cookie")).lower()
        self.assertIn("httponly", set_cookie_header)
        self.assertIn("samesite=lax", set_cookie_header)
        self.assertIn("hemada_session=", set_cookie_header)

    # 5. Senha incorreta
    def test_05_login_senha_incorreta_retorna_401(self):
        cadastrar_usuario(CadastroRequest(
            nome="Mario Teste",
            email="mario@hemada.com",
            senha="Correta123",
            confirmar_senha="Correta123",
        ))
        resp = Response()
        with self.assertRaises(HTTPException) as ctx:
            login_usuario(LoginRequest(email="mario@hemada.com", senha="Errada999"), resp)
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(resp.headers.getlist("set-cookie"), [])

    # 6. Acesso sem autenticação bloqueado e rotas protegidas no FastAPI
    def test_06_acesso_sem_autenticacao_bloqueado_e_rotas_protegidas(self):
        sessao_vazia = SessaoClienteSimulada()
        req = sessao_vazia.criar_request()
        with self.assertRaises(HTTPException) as ctx:
            obter_usuario_atual(req)
        self.assertEqual(ctx.exception.status_code, 401)

        # Verifica no roteador FastAPI que todas as rotas privadas exigem obter_usuario_atual
        rotas_privadas = {
            "/auth/me",
            "/uploads/",
            "/historico/",
            "/historico/{documento_id}",
            "/limpar-historico/",
            "/chat/",
        }
        todas_api_routes = []
        for rota in app.routes:
            if isinstance(rota, APIRoute):
                todas_api_routes.append(rota)
            elif hasattr(rota, "original_router"):
                todas_api_routes.extend(
                    sub for sub in rota.original_router.routes if isinstance(sub, APIRoute)
                )

        encontradas = set()
        for rota in todas_api_routes:
            if rota.path in rotas_privadas:
                deps = {d.call for d in rota.dependant.dependencies}
                self.assertIn(
                    obter_usuario_atual,
                    deps,
                    f"A rota {rota.methods} {rota.path} deve depender de obter_usuario_atual."
                )
                encontradas.add(rota.path)
        self.assertEqual(encontradas, rotas_privadas)

    # 7. Logout invalida sessão e limpa cookie
    def test_07_logout_encerra_sessao(self):
        sessao = SessaoClienteSimulada()
        self._cadastrar_e_logar(sessao, "Usuario Logout", "logout@hemada.com")
        cookies_antigos = dict(sessao.cookies)

        usuario_antes = obter_usuario_atual(sessao.criar_request())
        self.assertEqual(usuario_antes.email, "logout@hemada.com")

        resp_logout = Response()
        logout_usuario(sessao.criar_request("POST", "/auth/logout"), resp_logout)
        sessao.aplicar_set_cookies(resp_logout)
        self.assertNotIn("hemada_session", sessao.cookies)

        # Cookie antigo não deve mais autenticar
        with self.assertRaises(HTTPException) as ctx:
            obter_usuario_atual(sessao.criar_request(cookies_override=cookies_antigos))
        self.assertEqual(ctx.exception.status_code, 401)

    # 8. Persistência da sessão entre requisições e novo sessionmaker
    def test_08_persistencia_sessao_em_sqlite(self):
        sessao = SessaoClienteSimulada()
        usuario, _ = self._cadastrar_e_logar(sessao, "Sessao Persistente", "sessao@hemada.com")

        SessionNova = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        with patch("app.auth.SessionLocal", SessionNova):
            usuario_recuperado = obter_usuario_atual(sessao.criar_request())
            perfil = obter_perfil_atual(usuario_atual=usuario_recuperado)
            self.assertEqual(perfil["usuario"]["id"], usuario["id"])
            self.assertEqual(perfil["usuario"]["email"], "sessao@hemada.com")

    # 9 e 10. Separação de dados entre dois usuários e bloqueio de acesso a terceiros
    @patch.dict(os.environ, {"API_KEY": "gsk_teste"})
    @patch("requests.post")
    def test_09_e_10_separacao_e_bloqueio_entre_dois_usuarios(self, mock_post):
        resp_groq = MagicMock()
        resp_groq.status_code = 200
        resp_groq.json.return_value = {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps({
                        "resumo_geral": "Resumo teste.",
                        "assunto_principal": "Contrato",
                        "informacoes_importantes": ["Cláusula"],
                        "datas_identificadas": [],
                        "valores_monetarios": [],
                        "pessoas_e_empresas": [],
                        "pendencias": [],
                        "pontos_de_atencao": []
                    })
                }
            }]
        }

        resp_chat = MagicMock()
        resp_chat.status_code = 200
        resp_chat.json.return_value = {"choices": [{"message": {"content": "Resposta do documento."}}]}
        mock_post.side_effect = [resp_groq, resp_groq, resp_chat]

        sessao_a = SessaoClienteSimulada()
        sessao_b = SessaoClienteSimulada()
        self._cadastrar_e_logar(sessao_a, "Usuario Alfa", "alfa@hemada.com")
        self._cadastrar_e_logar(sessao_b, "Usuario Beta", "beta@hemada.com")

        usuario_a = obter_usuario_atual(sessao_a.criar_request())
        usuario_b = obter_usuario_atual(sessao_b.criar_request())

        up_a = processar_pdf(
            arquivo=self._criar_pdf_upload("doc_alfa.pdf", "Conteúdo privado de Alfa"),
            pergunta="",
            usuario_atual=usuario_a,
        )
        id_doc_a = up_a["documento_id"]

        up_b = processar_pdf(
            arquivo=self._criar_pdf_upload("doc_beta.pdf", "Conteúdo privado de Beta"),
            pergunta="",
            usuario_atual=usuario_b,
        )
        self.assertNotEqual(id_doc_a, up_b["documento_id"])

        # Histórico separado por usuário
        hist_a = listar_historico(usuario_atual=usuario_a)
        hist_b = listar_historico(usuario_atual=usuario_b)
        self.assertEqual([d.nome_arquivo for d in hist_a], ["doc_alfa.pdf"])
        self.assertEqual([d.nome_arquivo for d in hist_b], ["doc_beta.pdf"])

        # Usuário B NÃO pode ler, consultar no chat nem excluir documento do Usuário A
        with self.assertRaises(HTTPException) as ctx_get:
            obter_documento(id_doc_a, usuario_atual=usuario_b)
        self.assertEqual(ctx_get.exception.status_code, 403)

        with self.assertRaises(HTTPException) as ctx_chat:
            fazer_pergunta(PerguntaChat(documento_id=id_doc_a, pergunta="Resumo?"), usuario_atual=usuario_b)
        self.assertEqual(ctx_chat.exception.status_code, 403)

        with self.assertRaises(HTTPException) as ctx_del:
            excluir_documento(id_doc_a, usuario_atual=usuario_b)
        self.assertEqual(ctx_del.exception.status_code, 403)

        # Limpeza do histórico de B NÃO afeta documentos de A
        apagar_historico(usuario_atual=usuario_b)
        self.assertEqual(len(listar_historico(usuario_atual=usuario_b)), 0)
        self.assertEqual(len(listar_historico(usuario_atual=usuario_a)), 1)

        # Usuário A consulta seu próprio documento no chat e depois exclui
        chat_a = fazer_pergunta(PerguntaChat(documento_id=id_doc_a, pergunta="Resumo?"), usuario_atual=usuario_a)
        self.assertEqual(chat_a["resposta"], "Resposta do documento.")
        excluir_documento(id_doc_a, usuario_atual=usuario_a)
        self.assertEqual(len(listar_historico(usuario_atual=usuario_a)), 0)

    # 11. Migração segura preserva documentos antigos sem proprietário
    def test_11_migracao_segura_preserva_documentos_legados(self):
        legacy_db = os.path.join(self.temp_dir, "legado.db")
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            "CREATE TABLE documentos (id INTEGER PRIMARY KEY, nome_arquivo VARCHAR(255), "
            "total_paginas INTEGER, texto_extraido TEXT, resposta_ia TEXT)"
        )
        conn.execute(
            "INSERT INTO documentos (id, nome_arquivo, total_paginas, texto_extraido, resposta_ia) "
            "VALUES (1, 'antigo.pdf', 3, 'texto antigo', 'analise antiga')"
        )
        conn.commit()
        conn.close()

        legacy_engine = create_engine(f"sqlite:///{legacy_db}", connect_args={"check_same_thread": False})
        try:
            garantir_migracoes_seguras(legacy_engine)

            conn2 = sqlite3.connect(legacy_db)
            cols = [r[1] for r in conn2.execute("PRAGMA table_info(documentos)").fetchall()]
            rows = conn2.execute("SELECT id, nome_arquivo, usuario_id FROM documentos").fetchall()
            conn2.close()

            self.assertIn("usuario_id", cols)
            self.assertEqual(rows, [(1, "antigo.pdf", None)])
        finally:
            legacy_engine.dispose()


if __name__ == "__main__":
    unittest.main()
