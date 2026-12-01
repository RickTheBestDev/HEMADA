# Arquivo: app/auth.py
"""
Módulo de segurança, hash de senhas e gerenciamento de sessões persistentes do HEMADA.
Utiliza apenas biblioteca padrão do Python (hashlib PBKDF2-HMAC-SHA256, hmac, secrets)
e cookies HttpOnly armazenados de forma segura (hash SHA-256 do token) no SQLite.
"""

import os
import hmac
import hashlib
import secrets
from datetime import timedelta
from fastapi import Request, HTTPException

from app.database import SessionLocal, Usuario, Sessao, agora_utc_naive

COOKIE_SESSAO_NOME = "hemada_session"
DURACAO_SESSAO_DIAS = 7
ITERACOES_PBKDF2 = 200_000


def gerar_hash_senha(senha: str) -> str:
    """Gera hash seguro com salt aleatório usando PBKDF2-HMAC-SHA256."""
    salt = os.urandom(16).hex()
    chave_derivada = hashlib.pbkdf2_hmac(
        "sha256",
        senha.encode("utf-8"),
        salt.encode("utf-8"),
        ITERACOES_PBKDF2
    ).hex()
    return f"pbkdf2_sha256${ITERACOES_PBKDF2}${salt}${chave_derivada}"


def verificar_senha(senha: str, senha_hash: str) -> bool:
    """Verifica a senha informada comparando com o hash salvo em tempo constante."""
    try:
        algoritmo, iteracoes_str, salt, hash_esperado = senha_hash.split("$", 3)
        if algoritmo != "pbkdf2_sha256":
            return False
        iteracoes = int(iteracoes_str)
    except (ValueError, AttributeError):
        return False

    hash_calculado = hashlib.pbkdf2_hmac(
        "sha256",
        senha.encode("utf-8"),
        salt.encode("utf-8"),
        iteracoes
    ).hex()
    return hmac.compare_digest(hash_calculado, hash_esperado)


def _hash_token_sessao(token: str) -> str:
    """Calcula SHA-256 do token para armazenamento seguro no banco de dados."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def criar_sessao_usuario(banco, usuario_id: int) -> tuple[str, int]:
    """
    Cria uma nova sessão persistente para o usuário no SQLite.
    Retorna (token_bruto_para_cookie, max_age_em_segundos).
    """
    token = secrets.token_urlsafe(32)
    agora = agora_utc_naive()
    expira_em = agora + timedelta(days=DURACAO_SESSAO_DIAS)

    nova_sessao = Sessao(
        token_hash=_hash_token_sessao(token),
        usuario_id=usuario_id,
        criado_em=agora,
        expira_em=expira_em
    )
    banco.add(nova_sessao)
    banco.commit()
    return token, DURACAO_SESSAO_DIAS * 24 * 60 * 60


def remover_sessao(banco, token: str | None) -> None:
    """Remove a sessão correspondente ao token no banco SQLite."""
    if not token:
        return
    token_hash = _hash_token_sessao(token)
    sessao = banco.query(Sessao).filter(Sessao.token_hash == token_hash).first()
    if sessao:
        banco.delete(sessao)
        banco.commit()


def obter_usuario_por_token(banco, token: str | None) -> Usuario | None:
    """Retorna o usuário dono da sessão válida ou None se inexistente/expirada."""
    if not token:
        return None
    token_hash = _hash_token_sessao(token)
    sessao = banco.query(Sessao).filter(Sessao.token_hash == token_hash).first()
    if not sessao:
        return None

    if sessao.expira_em <= agora_utc_naive():
        banco.delete(sessao)
        banco.commit()
        return None

    return banco.query(Usuario).filter(Usuario.id == sessao.usuario_id).first()


def obter_usuario_atual(request: Request) -> Usuario:
    """
    Dependência FastAPI para proteger rotas privadas.
    Lê o cookie HttpOnly da requisição e valida a sessão persistente no SQLite.
    """
    token = request.cookies.get(COOKIE_SESSAO_NOME)
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Autenticação necessária. Faça login para acessar esta funcionalidade."
        )

    banco = SessionLocal()
    try:
        usuario = obter_usuario_por_token(banco, token)
        if not usuario:
            raise HTTPException(
                status_code=401,
                detail="Sessão inválida ou expirada. Faça login novamente."
            )
        # Garante acesso aos atributos após o fechamento da sessão
        banco.expunge(usuario)
        return usuario
    finally:
        banco.close()
