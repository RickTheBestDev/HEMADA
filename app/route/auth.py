# Arquivo: app/route/auth.py
"""
Rotas de autenticação do HEMADA: cadastro, login, logout e consulta do usuário atual.
"""

import re
from fastapi import APIRouter, HTTPException, Request, Response, Depends
from pydantic import BaseModel

from app.database import SessionLocal, Usuario
from app.auth import (
    COOKIE_SESSAO_NOME,
    gerar_hash_senha,
    verificar_senha,
    criar_sessao_usuario,
    remover_sessao,
    obter_usuario_atual,
)

auth_router = APIRouter(prefix="/auth", tags=["Autenticação"])

REGEX_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TAMANHO_MINIMO_SENHA = 6


class CadastroRequest(BaseModel):
    nome: str
    email: str
    senha: str
    confirmar_senha: str


class LoginRequest(BaseModel):
    email: str
    senha: str


def _serializar_usuario(usuario: Usuario) -> dict:
    """Retorna apenas os campos públicos seguros do usuário."""
    return {
        "id": usuario.id,
        "nome": usuario.nome,
        "email": usuario.email,
        "data_cadastro": usuario.data_cadastro.isoformat() if usuario.data_cadastro else None,
    }


@auth_router.post("/cadastro", status_code=201)
def cadastrar_usuario(dados: CadastroRequest):
    """Realiza o cadastro de um novo usuário após validar todos os campos e unicidade de e-mail."""
    nome_limpo = (dados.nome or "").strip()
    email_limpo = (dados.email or "").strip().lower()
    senha = dados.senha or ""
    confirmar_senha = dados.confirmar_senha or ""

    if len(nome_limpo) < 3:
        raise HTTPException(
            status_code=400,
            detail="Informe seu nome completo (mínimo de 3 caracteres)."
        )

    if len(nome_limpo) > 100:
        raise HTTPException(
            status_code=400,
            detail="O nome completo deve ter no máximo 100 caracteres."
        )

    if not email_limpo or not REGEX_EMAIL.match(email_limpo) or len(email_limpo) > 100:
        raise HTTPException(
            status_code=400,
            detail="Informe um endereço de e-mail válido."
        )

    if len(senha) < TAMANHO_MINIMO_SENHA or not senha.strip():
        raise HTTPException(
            status_code=400,
            detail=f"A senha deve conter pelo menos {TAMANHO_MINIMO_SENHA} caracteres."
        )

    if senha != confirmar_senha:
        raise HTTPException(
            status_code=400,
            detail="A senha e a confirmação de senha não conferem."
        )

    banco = SessionLocal()
    try:
        existente = banco.query(Usuario).filter(Usuario.email == email_limpo).first()
        if existente:
            raise HTTPException(
                status_code=409,
                detail="Já existe um usuário cadastrado com este e-mail."
            )

        novo_usuario = Usuario(
            nome=nome_limpo,
            email=email_limpo,
            senha_hash=gerar_hash_senha(senha),
        )
        banco.add(novo_usuario)
        banco.commit()
        banco.refresh(novo_usuario)

        return {
            "mensagem": "Cadastro realizado com sucesso.",
            "usuario": _serializar_usuario(novo_usuario),
        }
    finally:
        banco.close()


@auth_router.post("/login")
def login_usuario(dados: LoginRequest, response: Response):
    """Autentica o usuário por e-mail e senha, cria sessão persistente e define cookie HttpOnly."""
    email_limpo = (dados.email or "").strip().lower()
    senha = dados.senha or ""

    if not email_limpo or not REGEX_EMAIL.match(email_limpo) or not senha:
        raise HTTPException(
            status_code=400,
            detail="Informe e-mail e senha válidos para entrar."
        )

    banco = SessionLocal()
    try:
        usuario = banco.query(Usuario).filter(Usuario.email == email_limpo).first()
        if not usuario or not verificar_senha(senha, usuario.senha_hash):
            raise HTTPException(
                status_code=401,
                detail="E-mail ou senha incorretos."
            )

        token, max_age = criar_sessao_usuario(banco, usuario.id)
        response.set_cookie(
            key=COOKIE_SESSAO_NOME,
            value=token,
            httponly=True,
            samesite="lax",
            max_age=max_age,
            path="/"
        )

        return {
            "mensagem": "Login realizado com sucesso.",
            "usuario": _serializar_usuario(usuario),
        }
    finally:
        banco.close()


@auth_router.post("/logout")
def logout_usuario(request: Request, response: Response):
    """Encerra a sessão persistente no servidor e remove o cookie HttpOnly."""
    token = request.cookies.get(COOKIE_SESSAO_NOME)
    banco = SessionLocal()
    try:
        remover_sessao(banco, token)
    finally:
        banco.close()

    response.delete_cookie(key=COOKIE_SESSAO_NOME, path="/")
    return {"mensagem": "Logout realizado com sucesso."}


@auth_router.get("/me")
def obter_perfil_atual(usuario_atual: Usuario = Depends(obter_usuario_atual)):
    """Retorna os dados do usuário autenticado na sessão atual."""
    return {"usuario": _serializar_usuario(usuario_atual)}
